"""V2.2.4: delete a Look (blocked while an open event uses it; closed events keep working)."""
import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from liveframe import samples
from liveframe.app import make_handler
from liveframe.looks import LookError
from liveframe.studio import StudioError
from test_app import KEY, Base

SLUG = "orlando-expo"


class LookBase(Base):
    def own_look(self, name="Test look", lut="test_only.cube", seed=1, sig="shared.png"):
        """A Look with its own LUT and a signature PNG that may be shared with another Look."""
        lk, a = self.st.looks, self.st.home / "assets"
        cube = samples.write_cube(self.tmp / f"cube{seed}.cube")
        data = cube.read_bytes() + f"# {seed}\n".encode()  # a different file per seed
        return lk.save({"name": name, "lut": lk.add_file(lut, data),
                        "signature": lk.add_file(sig, (a / "frame.png").read_bytes()),
                        "signature_portrait": "", "style": "frame", "long_edge": 1600})

    def event_with(self, look, name="Orlando Expo"):
        return self.st.save_event({"name": name, "client": "Acme", "look": look, "client_mobile": "4075550123",
                                   "backend": "hub", "hub_key": KEY})


class TestDeleteLook(LookBase):
    def test_unused_look_is_deleted_with_its_own_files_but_not_shared_ones(self):
        a = self.st.home / "assets"
        look = self.own_look()
        other = self.own_look("Other look", lut="other.cube", seed=2)  # same signature PNG
        self.assertEqual(look["signature"], other["signature"])
        use = self.st.look_usage(look["slug"])
        self.assertEqual((use["open"], use["closed"], use["builtin"]), ([], [], False))
        r = self.st.delete_look(look["slug"])
        self.assertEqual(r["removed_files"], ["test_only.cube"])
        self.assertEqual(r["kept_files"], ["shared.png"])
        self.assertFalse((a / "test_only.cube").exists())
        self.assertTrue((a / "shared.png").exists())          # Other look still uses it
        self.assertNotIn(look["slug"], [x["slug"] for x in self.st.looks.all()])
        self.assertFalse(self.st.looks.get(other["slug"])["missing"])
        with self.assertRaises(LookError):
            self.st.delete_look(look["slug"])                  # already gone
        # last user of the PNG → now it goes too
        self.assertEqual(self.st.delete_look(other["slug"])["removed_files"], ["other.cube", "shared.png"])

    def test_look_of_live_or_open_event_cannot_be_deleted(self):
        look = self.own_look()
        self.event_with(look["slug"])
        self.event_with(look["slug"], "Second Show")
        self.st.set_status(SLUG, "live")
        use = self.st.look_usage(look["slug"])
        self.assertEqual([(e["name"], e["status"]) for e in use["open"]],
                         [("Orlando Expo", "live"), ("Second Show", "draft")])
        with self.assertRaises(StudioError) as cm:
            self.st.delete_look(look["slug"])
        self.assertIn("Orlando Expo (live)", str(cm.exception))
        self.assertIn("Second Show (draft)", str(cm.exception))
        self.assertTrue(self.st.looks.exists(look["slug"]))
        self.assertTrue((self.st.home / "assets" / "test_only.cube").exists())
        # switching the open events to another Look frees it
        other = self.own_look("Other look", lut="other.cube", seed=2)
        for slug in (SLUG, "second-show"):
            self.st.save_event({"name": self.st.event(slug).name, "look": other["slug"]}, slug)
        self.st.delete_look(look["slug"])
        self.assertFalse(self.st.looks.exists(look["slug"]))

    def test_closed_event_keeps_opening_with_its_photos(self):
        look = self.own_look()
        self.event_with(look["slug"])
        self.st.set_status(SLUG, "live")
        self.shoot("DSC1.JPG")
        self.tick()
        self.st.decide(SLUG, [p["name"] for p in self.st.photos(SLUG)], "approve")
        self.tick()
        sent = self.st.photos(SLUG, "sent")
        self.assertTrue(sent)
        before = {p.name: p.read_bytes() for p in self.st.event(SLUG).sent.iterdir()}
        self.st.set_status(SLUG, "closed")
        r = self.st.delete_look(look["slug"])
        self.assertEqual(r["removed_files"], [])                 # the closed event still points at them
        ev = self.st.summary(self.st.event(SLUG))                # still opens
        self.assertTrue(ev["look_removed"])
        self.assertEqual(ev["look_name"], "Test look")
        self.assertEqual(ev["lut"], "test_only.cube")
        self.assertEqual({p.name: p.read_bytes() for p in self.st.event(SLUG).sent.iterdir()}, before)
        self.assertNotIn("error", [e["status"] for e in self.st.events()])
        # Edit event without a Look keeps the treatment it had (the bug of losing the LUT on save)
        ev = self.st.save_event({"name": "Orlando Expo 2027", "client": "Acme", "look": ""}, SLUG)
        self.assertEqual((ev["lut"], ev["signature"], ev["long_edge"], ev["look_name"]),
                         ("test_only.cube", "shared.png", 1600, "Test look"))
        self.assertTrue(ev["look_removed"])

    def test_studio_looks_can_be_deleted_and_then_new_event_needs_a_look(self):
        use = self.st.look_usage("ecs-clean")
        self.assertTrue(use["builtin"])
        self.st.delete_look("ecs-clean")
        self.st.delete_look("original")  # V2.3 built-in
        r = self.st.delete_look("ecs-neutral")
        self.assertEqual(r["looks_left"], 0)
        self.assertEqual(self.st.looks.all(), [])
        self.assertFalse(self.st.setup()["look"])
        from liveframe.looks import Looks
        self.assertEqual(Looks(self.st.home).all(), [])          # the studio Looks don't come back by themselves
        with self.assertRaises(StudioError):
            self.st.save_event({"name": "No look", "look": "ecs-clean"})


class TestDeleteLookRoutes(LookBase):
    def setUp(self):
        super().setUp()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.st))
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        super().tearDown()

    def call(self, path, body=None):
        h = {"content-type": "application/json", "x-liveframe": "1"} if body is not None else {}
        req = urllib.request.Request(self.base + path, data=None if body is None else json.dumps(body).encode(),
                                     headers=h, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_usage_and_delete(self):
        look = self.own_look()
        self.event_with(look["slug"])
        self.st.set_status(SLUG, "live")
        code, body = self.call(f"/api/looks/{look['slug']}/usage")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["open"][0]["name"], "Orlando Expo")
        code, body = self.call(f"/api/looks/{look['slug']}/delete", {})
        self.assertEqual(code, 400)
        self.assertIn("Orlando Expo (live)", json.loads(body)["error"])
        self.st.set_status(SLUG, "closed")
        code, body = self.call(f"/api/looks/{look['slug']}/delete", {})
        self.assertEqual(code, 200, body)
        self.assertEqual(json.loads(body)["name"], "Test look")
        self.assertEqual(self.call(f"/api/looks/{look['slug']}/usage")[0], 400)
        code, body = self.call(f"/api/events/{SLUG}")
        self.assertTrue(json.loads(body)["look_removed"])
        code, html = self.call("/")
        self.assertIn(b"Look removed", html)
