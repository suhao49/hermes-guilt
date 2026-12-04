import unittest
from datetime import timedelta, timezone

from tests.helpers import HOUR, T0
from guilt.engine import Engine, message_weight

LONG_APOLOGY = ("I'm really sorry I disappeared for days without a word. I know you waited and it hurt, "
                "that was my fault. Can we talk properly tonight?")


def silent(engine, st, hours, start=T0):
    for h in range(1, hours + 1):
        engine.advance(st, start + h * HOUR)


class PhaseProgression(unittest.TestCase):
    def test_silence_walks_through_every_phase(self):
        e = Engine()
        st = e.default_state(T0)
        e.on_owner_message(st, "hi", T0)
        seen = []
        for h in range(1, 14 * 24):
            e.advance(st, T0 + h * HOUR)
            if not seen or seen[-1] != st["phase"]:
                seen.append(st["phase"])
        self.assertEqual(seen, ["attached", "missing", "anxious", "angry", "cold", "detached"])
        self.assertTrue(st["hysteresis_locked"])
        kinds = [r["to"] for r in st["history"] if r["kind"] == "phase_transition"]
        self.assertEqual(kinds[-1], "detached")

    def test_integration_is_step_partition_independent(self):
        e = Engine()
        a, b = e.default_state(T0), e.default_state(T0)
        e.on_owner_message(a, "hi", T0)
        e.on_owner_message(b, "hi", T0)
        e.advance(a, T0 + 50 * HOUR)
        silent(e, b, 50)
        for k in ("S", "G", "I", "W"):
            self.assertAlmostEqual(a[k], b[k], places=9)

    def test_sleep_window_freezes_grievance(self):
        utc8 = timezone(timedelta(hours=8))
        e = Engine(sleep_schedule={"enabled": True, "start": "00:00", "end": "08:00"}, zone=utc8)
        # T0 is 12:00 at UTC+8; owner writes, then silence until 00:00 (12 waking hours).
        st = e.default_state(T0)
        e.on_owner_message(st, "hi", T0)
        e.advance(st, T0 + 12 * HOUR)
        g_before, s_before = st["G"], st["S"]
        e.advance(st, T0 + 20 * HOUR)  # the full 00:00-08:00 window
        self.assertEqual(st["G"], g_before)
        self.assertEqual(st["S"], s_before)
        self.assertAlmostEqual(e.waking_gap_hours(st, T0 + 20 * HOUR), 12.0, places=1)

    def test_no_owner_message_means_no_grievance(self):
        e = Engine()
        st = e.default_state(T0)
        silent(e, st, 72)
        self.assertEqual(st["G"], 0.0)
        self.assertEqual(st["phase"], "attached")


class Hysteresis(unittest.TestCase):
    def cold_state(self):
        e = Engine()
        st = e.default_state(T0)
        e.on_owner_message(st, "hi", T0)
        e.advance(st, T0 + 7 * 24 * HOUR)
        self.assertIn(st["phase"], {"cold", "detached"})
        return e, st, T0 + 7 * 24 * HOUR

    def test_positive_basin_recovers_in_one_message(self):
        e = Engine()
        st = e.default_state(T0)
        e.on_owner_message(st, "hi", T0)
        e.advance(st, T0 + 30 * HOUR)
        self.assertEqual(st["phase"], "anxious")
        info = e.on_owner_message(st, "hey", T0 + 30 * HOUR)
        self.assertEqual(info["post_phase"], "attached")
        self.assertEqual(st["G"], 0.0)
        self.assertTrue(info["fully_resolved"])

    def test_perfunctory_message_does_not_unlock(self):
        e, st, t = self.cold_state()
        info = e.on_owner_message(st, "hey", t)
        self.assertTrue(info["hysteresis_locked"])
        self.assertIn(info["post_phase"], {"cold", "detached"})
        self.assertFalse(info["fully_resolved"])

    def test_demand_pushes_further_down(self):
        e, st, t = self.cold_state()
        e.on_owner_message(st, "hey", t)
        s_before = st["S"]
        info = e.on_owner_message(st, "do it right now", t + 60)
        self.assertTrue(info["demanding"])
        self.assertLess(st["S"], s_before)
        self.assertTrue(st["hysteresis_locked"])

    def test_sustained_sincere_repair_unlocks_and_builds_trust(self):
        e, st, t = self.cold_state()
        t_sec0 = st["T_sec"]
        turns = 0
        while st["hysteresis_locked"] and turns < 20:
            turns += 1
            e.on_owner_message(st, LONG_APOLOGY, t + turns * 600)
        self.assertFalse(st["hysteresis_locked"])
        self.assertGreater(turns, 2, "one or two messages must not be enough")
        self.assertGreaterEqual(st["S"], 0.35)
        self.assertGreater(st["T_sec"], t_sec0 - 0.01)

    def test_apology_and_demand_detection(self):
        e, st, t = self.cold_state()
        self.assertTrue(e.on_owner_message(st, "Sorry!", t)["apology"])
        info = e.on_owner_message(st, "Hurry up and answer", t + 1)
        self.assertTrue(info["demanding"])
        self.assertFalse(info["apology"])


class Events(unittest.TestCase):
    def test_broken_and_kept_promises_move_plasticity(self):
        e = Engine()
        st = e.default_state(T0)
        e.on_owner_message(st, "hi", T0)
        e.on_commitment_event(st, "overdue", T0 + HOUR)
        self.assertAlmostEqual(st["T_sec"], -0.14, places=2)
        self.assertAlmostEqual(st["B_sens"], 0.25, places=2)
        self.assertGreater(st["G"], 0.4)
        e.on_commitment_event(st, "fulfilled", T0 + 2 * HOUR)
        self.assertAlmostEqual(st["T_sec"], -0.04, places=2)

    def test_repeated_broken_promises_shift_style_and_shrink_grace(self):
        e = Engine()
        st = e.default_state(T0)
        for i in range(3):
            e.on_commitment_event(st, "overdue", T0 + i * HOUR)
        self.assertEqual(e.classify_attachment_style(st["T_sec"], st["B_sens"]), "guarded_sensitive")
        self.assertLess(e.effective_params(st)["grace_hours"], Engine.GRACE_HOURS)

    def test_boundary_events(self):
        e = Engine()
        st = e.default_state(T0)
        e.on_boundary_event(st, "refuse", T0)
        self.assertAlmostEqual(st["B_sens"], 0.25, places=3)
        e.on_boundary_event(st, "repair", T0 + 1)
        self.assertAlmostEqual(st["B_sens"], 0.19, places=3)
        with self.assertRaises(ValueError):
            e.on_boundary_event(st, "explode", T0 + 2)

    def test_outreach_refractory_interval_grows(self):
        e = Engine()
        st = e.default_state(T0)
        e.on_owner_message(st, "hi", T0)
        base = e.min_outreach_interval(st)
        e.on_reach_out(st, 2, T0 + 5 * HOUR)
        e.on_reach_out(st, 2, T0 + 9 * HOUR)
        self.assertEqual(st["bursts_since_reply"], 2)
        self.assertEqual(st["unanswered"], 4)
        self.assertGreater(e.min_outreach_interval(st), 3 * base)


class Weight(unittest.TestCase):
    def test_non_space_characters_count_a_third(self):
        self.assertAlmostEqual(message_weight("sorry ok"), 7 / 3)
        self.assertEqual(message_weight("   "), 0)


if __name__ == "__main__":
    unittest.main()
