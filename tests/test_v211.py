"""V2.1.1: New event creates the client gallery in the Hub by itself (no key for the photographer)."""
import unittest

from liveframe import hub, secrets
from liveframe.studio import StudioError
from test_app import KEY, STUDIO, Base


class TestV211(Base):
    def link(self):
        return self.st.save_hub_link(STUDIO)

    def test_setup_connects_once_and_checks_the_key(self):
        self.assertFalse(self.st.setup()["gallery"])
        with self.assertRaises(StudioError):
            self.st.save_hub_link("lf_" + "x" * 30)  # a gallery key, not the connection key
        with self.assertRaises(StudioError):
            self.st.save_hub_link("lfs_" + "x" * 30)  # the Hub says no
        self.assertFalse(hub.studio_linked())
        su = self.link()
        self.assertTrue(su["gallery"] and su["hub_linked"])
        self.assertEqual(secrets.get(hub.STUDIO_KEY), STUDIO)
        self.assertNotIn(STUDIO, (self.st.home / "settings.json").read_text())

    def test_new_event_creates_the_gallery(self):
        self.link()
        ev = self.new_event(hub_key="", client="Acme")
        self.assertTrue(ev["hub_key"])
        self.assertEqual(ev["gallery_link"], "https://hub.example/g/expo-abc123")
        (eid, req), = self.hub.events.items()
        self.assertTrue(eid.endswith(".orlando-expo") and eid.startswith("lf-"))
        self.assertEqual((req["title"], req["client"]), ("Orlando Expo", "Acme"))
        self.assertEqual(secrets.get("hub:orlando-expo"), KEY)
        self.assertNotIn(KEY, self.st.event_file("orlando-expo").read_text())  # key only in the Keychain
        # editing the event does not create a second gallery
        self.st.save_event({"name": "Orlando Expo", "client": "Acme", "lut": "warm.cube", "signature": "frame.png",
                            "client_mobile": "+1 407 555 0123"},
                           "orlando-expo")
        self.assertEqual(len(self.hub.events), 1)
        # welcome SMS carries the link
        from liveframe import sms
        from fakequo import QUO_KEY
        sms.save_key(QUO_KEY)
        r = self.st.send_sms("orlando-expo", "start")
        self.assertIn("https://hub.example/g/expo-abc123", r["message"])

    def test_offline_event_gets_its_gallery_later(self):
        self.link()
        self.hub.down = True
        ev = self.new_event(hub_key="")
        self.assertFalse(ev["hub_key"] or ev["gallery_link"])
        with self.assertRaises(StudioError):
            self.st.send_sms("orlando-expo", "start")
        self.hub.down = False
        self.st._gallery_try.clear()
        self.st.tick(online=True)
        ev = self.st.summary(self.st.event("orlando-expo"))
        self.assertTrue(ev["hub_key"])
        self.assertEqual(ev["gallery_link"], "https://hub.example/g/expo-abc123")

    def test_without_connection_nothing_is_asked(self):
        ev = self.new_event(hub_key="")
        self.assertFalse(ev["hub_key"])
        self.assertEqual(self.hub.events, {})
        with self.assertRaisesRegex(StudioError, "Setup"):
            self.st.send_sms("orlando-expo", "start")

    def test_manual_key_still_works(self):
        self.link()
        ev = self.new_event()  # hub_key=KEY pasted under Advanced (old way)
        self.assertTrue(ev["hub_key"])
        self.assertEqual(self.hub.events, {})


if __name__ == "__main__":
    unittest.main()
