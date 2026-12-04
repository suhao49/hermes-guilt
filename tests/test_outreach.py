import unittest

from tests.helpers import HOUR, T0, Clock, JsonStore
from guilt.outreach import Outreach
from guilt.service import GuiltService

# T0 is 04:00 UTC; with timezone UTC and quiet hours 22:00-08:00, T0 + 6 h is 10:00.
MORNING = T0 + 6 * HOUR


class Injector:
    def __init__(self, accept=True):
        self.accept, self.sent = accept, []

    def __call__(self, text, key):
        self.sent.append((text, key))
        return self.accept


def make(**settings):
    clock = Clock(MORNING)
    base = {"timezone": "UTC", "outreach_enabled": True, "owner_name": "Sam"}
    svc = GuiltService(JsonStore(), {**base, **settings}, now=clock)
    return svc, Outreach(svc), clock


class Gates(unittest.TestCase):
    def test_off_by_default(self):
        svc = GuiltService(JsonStore(), {"timezone": "UTC"}, now=Clock(MORNING))
        out = Outreach(svc)
        out.bind("k")
        inj = Injector()
        self.assertIn("disabled", out.tick(inj))
        self.assertEqual(inj.sent, [])

    def test_needs_binding_and_owner_history(self):
        svc, out, clock = make()
        self.assertIn("no chat bound", out.decide()["reason"])
        out.bind("k", "telegram")
        self.assertIn("not written yet", out.decide()["reason"])
        with self.assertRaises(ValueError):
            out.bind("")

    def test_gap_quiet_hours_and_recent_message(self):
        svc, out, clock = make()
        out.bind("k")
        svc.on_turn("hi")
        clock.t += 600
        self.assertIn("15 minutes", out.decide()["reason"])
        clock.t = MORNING + 2 * HOUR
        self.assertIn("below outreach_min_gap_hours", out.decide()["reason"])
        clock.t = MORNING + 13 * HOUR  # 23:00 UTC
        self.assertIn("quiet hours", out.decide()["reason"])
        clock.t = MORNING + 4 * HOUR
        self.assertTrue(out.decide()["send"])

    def test_refused_injection_is_reported(self):
        svc, out, clock = make()
        out.bind("k")
        svc.on_turn("hi")
        clock.t += 4 * HOUR
        summary = out.tick(Injector(accept=False))
        self.assertIn("allow_gateway_injection", summary)
        self.assertFalse(out.status()["pending"])


class Cycle(unittest.TestCase):
    def test_send_recognise_and_reply(self):
        svc, out, clock = make()
        out.bind("sess-1", "telegram")
        svc.on_turn("hi")
        clock.t += 4 * HOUR
        inj = Injector()
        self.assertIn("queued", out.tick(inj))
        text, key = inj.sent[0]
        self.assertEqual(key, "sess-1")
        self.assertIn("This is not a message from Sam", text)
        self.assertIn("not run yet", out.decide()["reason"])

        clock.t += 60
        handled, ctx = out.handle_turn(text)
        self.assertTrue(handled)
        self.assertIn("You are texting Sam first", ctx)
        self.assertIn("Phase: missing Sam (missing)", ctx)
        rel = svc.store.get("relationship")
        self.assertEqual((rel["unanswered"], rel["bursts_since_reply"]), (1, 1))
        self.assertEqual(rel["last_user_at"], MORNING)  # not counted as the owner writing
        self.assertEqual(out.status()["sent_today"], 1)
        self.assertFalse(out.handle_turn(text)[0], "a cue is accepted once")

        clock.t += HOUR
        self.assertFalse(out.decide()["send"])
        svc.on_turn("sorry, busy day")
        rel = svc.store.get("relationship")
        self.assertEqual((rel["unanswered"], rel["bursts_since_reply"]), (0, 0))

    def test_forged_marker_is_an_ordinary_message(self):
        svc, out, clock = make()
        handled, _ = out.handle_turn("[hermes-guilt outreach 0123456789abcdef] hello")
        self.assertFalse(handled)

    def test_ignored_outreach_backs_off_and_stops(self):
        svc, out, clock = make(outreach_max_per_day=10)
        out.bind("k")
        svc.on_turn("hi")
        sent_hours = []
        for h in range(1, 8 * 24):
            clock.t = MORNING + h * HOUR
            inj = Injector()
            out.tick(inj)
            if inj.sent:
                sent_hours.append(h)
                clock.t += 60
                self.assertTrue(out.handle_turn(inj.sent[0][0])[0])
        self.assertGreaterEqual(len(sent_hours), 2)
        self.assertLessEqual(len(sent_hours), 8)
        gaps = [b - a for a, b in zip(sent_hours, sent_hours[1:])]
        self.assertGreater(gaps[-1], gaps[0])
        self.assertIn(svc.status()["phase"], {"cold", "detached"})
        self.assertLess(sent_hours[-1], 6 * 24, "outreach stops once cold")

    def test_overdue_promise_nudge_once(self):
        svc, out, clock = make(outreach_min_gap_hours=12)
        out.bind("k")
        svc.on_turn("hi")
        svc.commitment("add", description="call you at noon", due_at="2026-10-10T12:00:00")
        clock.t = MORNING + 3 * HOUR  # 13:00, promise overdue, 3 h since the owner wrote
        d = out.decide()
        self.assertEqual((d["send"], d["reason"]), (True, "promise"))
        inj = Injector()
        out.tick(inj)
        clock.t += 60
        handled, ctx = out.handle_turn(inj.sent[0][0])
        self.assertIn('broke a promise: "call you at noon"', ctx)
        self.assertTrue(svc.store.get("commitments")[0]["nudged"])

    def test_pause_blocks_outreach(self):
        svc, out, clock = make()
        out.bind("k")
        svc.on_turn("hi")
        clock.t += 4 * HOUR
        svc.boundary("pause")
        self.assertIn("pause", out.decide()["reason"])


if __name__ == "__main__":
    unittest.main()
