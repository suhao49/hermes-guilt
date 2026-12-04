import unittest

from tests.helpers import HOUR, T0, Clock, JsonStore
from guilt.service import GuiltService, message_text


def make(settings=None):
    clock = Clock()
    return GuiltService(JsonStore(), settings or {"timezone": "UTC"}, now=clock), clock


class Turns(unittest.TestCase):
    def test_calm_turns_inject_nothing(self):
        svc, clock = make()
        self.assertIsNone(svc.on_turn("hello"))
        clock.t += 600
        self.assertIsNone(svc.on_turn("and another thing"))

    def test_quiet_setting_off_always_injects(self):
        svc, clock = make({"timezone": "UTC", "quiet_when_attached": False})
        self.assertIn("first message", svc.on_turn("hello"))
        clock.t += 600
        text = svc.on_turn("again")
        self.assertIn("Phase: close and settled", text)
        self.assertNotIn("silent for", text)

    def test_long_silence_is_reported_and_locks(self):
        svc, clock = make({"timezone": "UTC", "owner_name": "Sam", "show_numbers": True})
        svc.on_turn("hello")
        clock.t += 7 * 24 * HOUR
        text = svc.on_turn("hey")
        self.assertIn("Sam had been silent for 168.0 h", text)
        self.assertIn("Hysteresis lock is on", text)
        self.assertIn("Repair turns so far: 1", text)
        self.assertIn("Raw state: S=", text)
        self.assertNotIn("<<OWNER>>", text)

    def test_repair_until_unlocked(self):
        svc, clock = make()
        svc.on_turn("hello")
        clock.t += 7 * 24 * HOUR
        texts = []
        for _ in range(15):
            clock.t += 600
            texts.append(svc.on_turn("I'm truly sorry I vanished for a week without a word, that was my fault "
                                     "and I know it hurt. I want to make it right with you tonight."))
            if "lock has just released" in (texts[-1] or ""):
                break
        self.assertIn("lock has just released", texts[-1])
        self.assertGreater(len(texts), 2)
        self.assertFalse(svc.status()["hysteresis_locked"])

    def test_multimodal_message_text(self):
        self.assertEqual(message_text([{"type": "text", "text": "a"}, {"type": "image_url"}, "b"]), "a\nb")


class Scope(unittest.TestCase):
    def test_filters(self):
        svc, _ = make({"owner_ids": ["42"], "platforms": ["telegram", "cli"]})
        self.assertTrue(svc.applies(platform="telegram", sender_id="42"))
        self.assertFalse(svc.applies(platform="telegram", sender_id="7"))
        self.assertFalse(svc.applies(platform="discord", sender_id="42"))
        self.assertFalse(svc.applies(platform="telegram", sender_id="42", parent_session_id="p"))
        svc2, _ = make({})
        self.assertTrue(svc2.applies(platform="cli"))
        self.assertFalse(svc2.applies(platform="cron"))


class Commitments(unittest.TestCase):
    def test_lifecycle_and_overdue_detection(self):
        svc, clock = make()
        svc.on_turn("hi")
        a = svc.commitment("add", description="call tonight", due_at="2026-10-10T20:00:00")["added"]
        b = svc.commitment("add", description="watch the film", due_at="2026-10-12T22:00:00",
                           starts_at="2026-10-12T18:00:00")["added"]
        self.assertEqual(len(svc.commitment("list")["commitments"]), 2)
        clock.t = T0 + 20 * HOUR  # past the first deadline (2026-10-10 20:00 UTC = T0 + 16 h)
        text = svc.on_turn("hey")
        self.assertIn('Broken promise(s) from the user: "call tonight"', text)
        st = svc.status()
        self.assertLess(st["T_sec"], 0)
        with self.assertRaises(ValueError):
            svc.commitment("cancel", commitment_id=a["id"])
        clock.t = T0 + (2 * 24 + 15) * HOUR  # inside the second window
        self.assertIn('Promise(s) due now', svc.on_turn("evening"))
        t_before = svc.status()["T_sec"]
        svc.commitment("fulfill", commitment_id=b["id"])
        self.assertGreater(svc.status()["T_sec"], t_before)
        open_items = svc.commitment("list")["commitments"]
        self.assertEqual([(c["id"], c["status"]) for c in open_items], [(a["id"], "overdue")])

    def test_validation(self):
        svc, _ = make()
        with self.assertRaises(ValueError):
            svc.commitment("add", description="x", due_at="2020-01-01T00:00:00")
        with self.assertRaises(ValueError):
            svc.commitment("add", description="", due_at="2030-01-01T00:00:00")
        with self.assertRaises(ValueError):
            svc.commitment("fulfill", commitment_id="nope")
        c = svc.commitment("add", description="x", due_at="2030-01-01T00:00:00Z")["added"]
        svc.commitment("cancel", commitment_id=c["id"])
        with self.assertRaises(ValueError):
            svc.commitment("fulfill", commitment_id=c["id"])


class Admin(unittest.TestCase):
    def test_boundary_history_reset(self):
        svc, clock = make()
        svc.on_turn("hi")
        self.assertEqual(svc.boundary("refuse")["recorded"], "refuse")
        self.assertTrue(any(r["kind"] == "boundary" for r in svc.history()))
        svc.reset()
        self.assertEqual(svc.history(), [])
        self.assertEqual(svc.status()["B_sens"], 0.15)


if __name__ == "__main__":
    unittest.main()
