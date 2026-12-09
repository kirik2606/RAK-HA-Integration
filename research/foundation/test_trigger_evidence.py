"""Synthetic evidence only; no automation is scheduled or run."""
from datetime import datetime
import unittest
from zoneinfo import ZoneInfo
from custom_components.rak_ha.trigger_evidence import TransitionEvidence, interval_window


class EvidenceTests(unittest.TestCase):
    def make(self, hold=0):
        return TransitionEvidence({"type": "transition", "field": "ignition",
            "from": False, "to": True, "hold_seconds": hold}, max_gap=10)

    def test_baseline_and_reconnect(self):
        e = self.make()
        def sample(value, time, quality="valid", connected=True):
            return e.observe(value, observed=time, quality=quality, connected=connected)
        self.assertFalse(sample(True, 0))
        self.assertFalse(sample(True, 1))
        self.assertFalse(sample(False, 2))
        self.assertTrue(sample(True, 3))
        self.assertFalse(sample(True, 4))
        self.assertFalse(sample(None, 5, "unknown"))
        self.assertFalse(sample(True, 6))
        self.assertFalse(sample(False, 7, connected=False))
        self.assertFalse(sample(True, 8))
        self.assertFalse(sample(False, 9))
        self.assertFalse(sample(True, 30))
        self.assertFalse(sample(False, 31))
        self.assertTrue(sample(True, 32))

    def test_dwell_and_repeated_timestamp(self):
        e = self.make(5)
        def sample(value, time):
            return e.observe(value, observed=time, quality="valid", connected=True)
        self.assertFalse(sample(False, 0))
        self.assertFalse(sample(True, 1))
        self.assertFalse(sample(True, 1))
        self.assertFalse(sample(True, 5))
        self.assertTrue(sample(True, 6))
        self.assertFalse(sample(True, 7))
        self.assertFalse(sample(False, 7))
        self.assertFalse(sample(True, 8))

    def test_threshold_zero(self):
        e = TransitionEvidence({"type": "threshold", "field": "rpm", "direction": "above",
                                "value": 0, "hold_seconds": 0}, max_gap=10)
        self.assertFalse(e.observe(0, quality="valid", observed=1, connected=True))
        self.assertTrue(e.observe(1, quality="valid", observed=2, connected=True))

    def test_midnight_and_dst_fold(self):
        trigger = {"type": "interval", "minutes": 5, "start": "22:00", "end": "06:00",
                   "weekdays": [5]}
        zone = ZoneInfo("Europe/Amsterdam")
        for fold in (0, 1):
            t = datetime(2026, 10, 25, 2, 30, tzinfo=zone, fold=fold)
            self.assertEqual(interval_window(trigger, t), "2026-10-24")
        self.assertIsNone(interval_window(trigger, datetime(2026, 10, 25, 6, tzinfo=zone)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
