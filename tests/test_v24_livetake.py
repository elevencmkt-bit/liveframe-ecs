"""V2.4 LiveTake: a highlights video of up to 30 s from a few clips, cut on the beat, approved before export."""
import json
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from liveframe import livetake as L
from liveframe import samples, tools
from liveframe.app import make_handler
from test_app import Base

SLUG = "orlando-expo"


def clip(name, d, motion=None):
    return {"name": name, "duration": d, "motion": motion or [], "mfps": 10}


class TestPlan(Base):
    def test_cuts_land_on_the_beat_and_fit_in_30s(self):
        clips = [clip(f"C000{i}.MP4", 12.0) for i in range(1, 9)]
        p = L.make_plan(clips, {}, 120, 0.3)
        period = 0.5
        self.assertLessEqual(p["total"], L.MAX_TOTAL)
        self.assertEqual(p["total"], round(p["body"] + L.END_CARD, 3))
        for s in p["segments"]:
            self.assertAlmostEqual(s["at"] / period, round(s["at"] / period), places=6)       # starts on a beat
            self.assertAlmostEqual(s["length"] / period, s["beats"], places=6)
            self.assertGreaterEqual(s["length"], L.MIN_SEG)
            self.assertLessEqual(s["length"], L.MAX_SEG)
            self.assertLessEqual(s["start"] + s["length"], 12.0)
        self.assertGreater(p["body"], 27)                                                     # fills the 30 s
        self.assertEqual([s["clip"] for s in p["segments"]], [c["name"] for c in clips])

    def test_few_clips_make_a_shorter_video_not_slow_shots(self):
        p = L.make_plan([clip("a.mp4", 20.0), clip("b.mp4", 20.0)], {}, 120, 0)
        self.assertTrue(all(s["length"] <= L.MAX_SEG for s in p["segments"]))
        self.assertLess(p["total"], 16)

    def test_too_many_clips_are_left_out_with_a_warning(self):
        clips = [clip(f"c{i:02d}.mp4", 5.0) for i in range(40)]
        p = L.make_plan(clips, {}, 120, 0)
        self.assertEqual(len(p["segments"]), 28)  # 28 s of body / 1 s minimum shot
        self.assertEqual(len(p["skipped"]), 12)
        self.assertTrue(any("Only 28 clips fit" in w for w in p["warnings"]))

    def test_short_clip_and_manual_in_point(self):
        p = L.make_plan([clip("short.mp4", 0.6), clip("b.mp4", 10.0), clip("c.mp4", 10.0)],
                        {"b.mp4": {"in": 9.5, "crop": "right"}}, 120, 0)
        self.assertEqual(p["skipped"], ["short.mp4", "b.mp4"])  # b has only 0.5 s after its in-point
        p = L.make_plan([clip("b.mp4", 10.0)], {"b.mp4": {"in": 2.0, "crop": "left"}}, 120, 0)
        s = p["segments"][0]
        self.assertEqual((s["start"], s["crop"], s["auto"]), (2.0, "left", False))

    def test_best_part_middle_or_where_it_moves(self):
        self.assertAlmostEqual(L.best_start([], 10, 10.0, 2.0), 4.0)
        flat = [1.0] * 100
        self.assertAlmostEqual(L.best_start(flat, 10, 10.0, 2.0), 4.0, delta=0.11)
        busy = [1.0] * 100
        for i in range(65, 85):
            busy[i] = 30.0                         # the action is at 6.5–8.5 s
        self.assertGreater(L.best_start(busy, 10, 10.0, 2.0), 5.5)
        shaky = [1.0] * 100
        for i in range(0, 4):
            shaky[i] = 80.0                         # camera still moving at the very start
        self.assertGreater(L.best_start(shaky, 10, 10.0, 2.0), 0.5)

    def test_order_numbered_names_or_recording_time(self):
        self.assertEqual(L.order_clips([{"name": "10_end.mp4"}, {"name": "2_mid.mp4"}, {"name": "1-start.mp4"}]),
                         ["1-start.mp4", "2_mid.mp4", "10_end.mp4"])
        self.assertEqual(L.order_clips([{"name": "C0002.MP4", "created": 100}, {"name": "C0001.MP4", "created": 200}]),
                         ["C0002.MP4", "C0001.MP4"])

    def test_beat_of_a_click_track(self):
        track = samples.write_track(self.tmp / "t.m4a", 30, bpm=128)
        bpm, off = L.read_beat(track)
        self.assertAlmostEqual(bpm, 128, delta=1.0)
        self.assertLess(min(off % (60 / 128), 60 / 128 - off % (60 / 128)), 0.05)


class TestLiveTake(Base):
    def setUp(self):
        super().setUp()
        L.SETTLE = 0.0
        self.new_event()
        self.ev = self.st.event(SLUG)
        self.ev.video.mkdir(parents=True, exist_ok=True)
        samples.write_clip(self.ev.video / "C0001.MP4", 5, "testsrc2")
        samples.write_clip(self.ev.video / "C0002.MP4", 5, "smptebars")
        samples.write_clip(self.ev.video / "C0003.MP4", 4, "testsrc2", portrait=True)
        samples.write_track(self.st.home / "assets" / "beat.m4a", 40, bpm=120)
        self.lt = L.LiveTake(self.st)

    def tearDown(self):
        self.lt.stop()
        L.SETTLE = 3.0
        super().tearDown()

    def cycle(self, timeout=120):
        """Until every clip is read and the preview matches the plan (the app's worker may help)."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            self.lt.work_once(SLUG)
            info = self.lt.info(SLUG)
            waiting = [c for c in info["clips"] if not c["ready"] and not c["error"] and not c["removed"]]
            if not waiting and info["preview_current"] and info["preview"].get("status") in ("ready", "error"):
                return info
            time.sleep(0.1)
        self.fail("LiveTake did not finish")

    def test_folder_to_preview_to_approved_final(self):
        self.lt.save_setup(SLUG, {"music": "beat.m4a", "title": "Orlando Expo"})
        self.lt.work_once(SLUG)  # first sight of each clip: waits until the copy is done
        self.cycle()
        info = self.lt.info(SLUG)
        self.assertEqual([c["ready"] for c in info["clips"]], [True, True, True])
        self.assertEqual(info["preview"]["status"], "ready", info["preview"])
        self.assertTrue(info["preview_current"])
        self.assertEqual(info["beat"]["from"], "track")
        pv = self.lt.video(SLUG, "preview")
        self.assertAlmostEqual(tools.media_duration(pv), info["plan"]["total"], delta=0.2)

        # edits: new order, an in-point, a crop, a removed clip → a new preview, the old approval is void
        self.lt.edit(SLUG, {"order": ["C0003.MP4", "C0001.MP4", "C0002.MP4"]})
        self.lt.edit(SLUG, {"name": "C0001.MP4", "in": 0.5, "crop": "left"})
        info = self.lt.edit(SLUG, {"name": "C0002.MP4", "removed": True})
        self.assertFalse(info["preview_current"])
        with self.assertRaises(L.LiveTakeError):
            self.lt.approve(SLUG, info["hash"])          # Levi must see the new preview first
        self.cycle()
        info = self.lt.info(SLUG)
        self.assertEqual([s["clip"] for s in info["plan"]["segments"]], ["C0003.MP4", "C0001.MP4"])
        self.assertEqual(info["plan"]["segments"][1]["start"], 0.5)
        self.assertEqual(info["plan"]["segments"][1]["crop"], "left")
        with self.assertRaises(L.LiveTakeError):
            self.lt.approve(SLUG, "stale")
        info = self.lt.approve(SLUG, info["hash"])
        self.assertIn(info["final"]["status"], ("queued", "rendering"))   # the export queue takes it
        deadline = time.time() + 180
        while self.lt.info(SLUG)["final"].get("status") not in ("done", "error") and time.time() < deadline:
            time.sleep(0.3)
        res = self.lt.info(SLUG)["final"]
        self.assertEqual(res["status"], "done", res)
        out = Path(res["file"])
        self.assertEqual(out.name, f"{SLUG}-livetake.mp4")
        r = __import__("subprocess").run([tools.ffmpeg(), "-hide_banner", "-i", str(out)], capture_output=True, text=True)
        self.assertIn("1080x1920", r.stderr)
        self.assertIn("Audio: aac", r.stderr)
        self.assertAlmostEqual(res["duration"], info["plan"]["total"], delta=0.2)
        self.assertLessEqual(res["duration"], 30.05)
        info = self.lt.info(SLUG)
        self.assertTrue(info["approved_current"] and info["final_current"])
        kinds = {t["kind"] for t in info["timings"]}
        self.assertEqual(kinds, {"clip", "preview", "final"})

        # changing anything after the approval asks for a new one; the exported file stays
        info = self.lt.edit(SLUG, {"name": "C0002.MP4", "removed": False})
        self.assertTrue(info["approved"])
        self.assertFalse(info["approved_current"])
        self.assertTrue(out.exists())

    def test_without_a_track_it_still_works_and_says_so(self):
        self.lt.work_once(SLUG)
        self.cycle()
        info = self.lt.info(SLUG)
        self.assertEqual(info["preview"]["status"], "ready", info["preview"])
        self.assertEqual(info["beat"]["from"], "default")
        self.assertTrue(any("No track yet" in w for w in info["warnings"]))

    def test_broken_file_is_reported_not_retried_forever(self):
        (self.ev.video / "C0009.MP4").write_bytes(b"not a video")
        self.lt.work_once(SLUG)
        self.cycle()
        info = self.lt.info(SLUG)
        bad = [c for c in info["clips"] if c["name"] == "C0009.MP4"][0]
        self.assertFalse(bad["ready"])
        self.assertTrue(bad["error"])
        self.assertEqual(info["preview"]["status"], "ready")  # the others still make the video

    def test_setup_validation(self):
        with self.assertRaises(L.LiveTakeError):
            self.lt.save_setup(SLUG, {"music": "missing.m4a"})
        with self.assertRaises(L.LiveTakeError):
            self.lt.save_setup(SLUG, {"bpm": 400})
        info = self.lt.save_setup(SLUG, {"bpm": "", "end_line1": "Acme", "use_look": False})
        self.assertEqual(info["setup"]["end_line1"], "Acme")
        self.assertEqual(info["look"]["mode"], "none")
        self.assertEqual(self.lt.info(SLUG)["setup"]["title"], "Orlando Expo")  # defaults to the event name

    def test_add_clip_and_music(self):
        import io
        data = (self.ev.video / "C0001.MP4").read_bytes()
        r = self.lt.add_clip(SLUG, "../My clip.mp4", io.BytesIO(data), len(data))
        self.assertEqual(r["name"], "My_clip.mp4")
        self.assertTrue((self.ev.video / "My_clip.mp4").exists())
        with self.assertRaises(L.LiveTakeError):
            self.lt.add_clip(SLUG, "photo.jpg", io.BytesIO(b"x"), 1)
        song = (self.st.home / "assets" / "beat.m4a").read_bytes()
        self.assertEqual(self.lt.add_music("Song 1.m4a", song), "Song_1.m4a")
        with self.assertRaises(L.LiveTakeError):
            self.lt.add_music("song.m4a", b"nope")


class TestScreen(Base):
    def test_routes_and_video_ranges(self):
        L.SETTLE = 0.0
        try:
            self.new_event()
            ev = self.st.event(SLUG)
            ev.video.mkdir(parents=True, exist_ok=True)
            samples.write_clip(ev.video / "C0001.MP4", 4, "testsrc2")
            srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.st))
            import threading
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"

            def call(path, body=None, headers=None):
                req = urllib.request.Request(base + path, data=None if body is None else json.dumps(body).encode(),
                                             method="GET" if body is None else "POST",
                                             headers={"x-liveframe": "1", "content-type": "application/json",
                                                      **(headers or {})})
                with urllib.request.urlopen(req, timeout=60) as r:
                    return r.status, r.headers, r.read()
            try:
                _, _, b = call(f"/api/events/{SLUG}/livetake")
                self.assertEqual(json.loads(b)["clips"][0]["name"], "C0001.MP4")
                deadline = time.time() + 90
                while time.time() < deadline:
                    d = json.loads(call(f"/api/events/{SLUG}/livetake")[2])
                    if d["preview_current"]:
                        break
                    time.sleep(0.3)
                self.assertTrue(d["preview_current"], d)
                code, h, body = call(f"/livetake/{SLUG}/preview.mp4", headers={"range": "bytes=0-99"})
                self.assertEqual(code, 206)
                self.assertEqual(len(body), 100)
                self.assertTrue(h["Content-Range"].startswith("bytes 0-99/"))
                code, h, body = call(f"/livetake-thumb/{SLUG}/C0001.MP4?t=1&crop=right")
                self.assertEqual(h["Content-Type"], "image/jpeg")
                _, _, b = call(f"/api/events/{SLUG}/livetake/edit", {"name": "C0001.MP4", "crop": "right"})
                self.assertEqual(json.loads(b)["clips"][0]["crop"], "right")
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    call(f"/api/events/{SLUG}/livetake/edit", {"name": "C0001.MP4", "crop": "diagonal"})
                self.assertEqual(cm.exception.code, 400)
                html = call("/")[2].decode()
                self.assertIn("renderLiveTake", html)
            finally:
                srv.shutdown()
                srv.server_close()
                self.st.livetake.stop()
        finally:
            L.SETTLE = 3.0
