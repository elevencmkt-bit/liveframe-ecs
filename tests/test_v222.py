"""V2.2.2: review box with a 100% view of the camera original (focus check)."""
import io

from PIL import Image

import test_app
from liveframe.state import Ledger

SLUG = "orlando-expo"


class TestFocusOriginal(test_app.TestScreen):
    def test_original_full_size_and_fallback(self):
        self.new_event(long_edge="600")
        self.st.set_status(SLUG, "live")
        self.shoot("DSC0001.JPG")
        self.tick()
        name = self.st.photos(SLUG, "review")[0]["name"]
        code, jpg = self.call(f"/original/{SLUG}/{name}")
        self.assertEqual(code, 200)
        with Image.open(io.BytesIO(jpg)) as im:
            self.assertEqual(im.size, (900, 600))            # the camera JPEG, not the 600 px output
        self.assertEqual(self.st.focus_photo(SLUG, name), self.st._original(
            self.st.event(SLUG), Ledger(self.st.event(SLUG).state_db), name))
        # also from Rejected, and the treated photo when the original is gone
        self.st.decide(SLUG, [name], "reject")
        self.st._original(self.st.event(SLUG), Ledger(self.st.event(SLUG).state_db), name).unlink()
        code, jpg = self.call(f"/original/{SLUG}/{name}")
        self.assertEqual(code, 200)
        with Image.open(io.BytesIO(jpg)) as im:
            self.assertEqual(max(im.size), 600)

    def test_unknown_or_bad_name(self):
        self.new_event()
        self.assertEqual(self.call(f"/original/{SLUG}/nope.jpg")[0], 404)
        self.assertEqual(self.call(f"/original/{SLUG}/..%2Fstate.db")[0], 404)

    def test_screen_has_review_box(self):
        code, html = self.call("/")
        self.assertEqual(code, 200)
        for s in (b'<dialog id="rv" class="review">', b"function openReview", b"/original/", b"FTP Power Save: Off"):
            self.assertIn(s, html)
        self.assertNotIn(b"sends in batches", html)
