"""Ledger policy tests, no command sender or real vehicle."""
import unittest
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from uuid import uuid4

from custom_components.rak_ha.execution import (
    LimitDenied, MAX_JOURNAL, prepare_vehicle, reserve_start, validate, vehicle_scope,
)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.data = {"server_id": str(uuid4()), "vehicles": {}}
        self.scope = vehicle_scope("synthetic")
        self.zone = ZoneInfo("Europe/Amsterdam")
        self.base = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)

    def test_limit_and_interval(self):
        reserve_start(self.data, self.scope, self.base, self.zone)
        with self.assertRaises(LimitDenied):
            reserve_start(self.data, self.scope, self.base + timedelta(minutes=59), self.zone)
        reserve_start(self.data, self.scope, self.base + timedelta(hours=1), self.zone)
        with self.assertRaises(LimitDenied):
            reserve_start(self.data, self.scope, self.base + timedelta(hours=2), self.zone)
        reserve_start(self.data, self.scope, self.base + timedelta(days=1), self.zone)
        validate(self.data)

    def test_clock_rollback(self):
        reserve_start(self.data, self.scope, self.base, self.zone)
        with self.assertRaises(LimitDenied):
            reserve_start(self.data, self.scope, self.base - timedelta(seconds=1), self.zone)

    def test_journal_pruning_does_not_remove_limits(self):
        reserve_start(self.data, self.scope, self.base, self.zone)
        reserve_start(self.data, self.scope, self.base + timedelta(hours=1), self.zone)
        vehicle = self.data["vehicles"][self.scope]
        for _ in range(MAX_JOURNAL + 10):
            vehicle["journal"].append({
                "attempt_id": str(uuid4()), "at": (self.base + timedelta(hours=1)).isoformat(),
                "action": "start", "origin": "automatic", "status": "blocked",
            })
        prepare_vehicle(self.data, self.scope, self.base + timedelta(hours=2))
        self.assertEqual(len(vehicle["journal"]), MAX_JOURNAL)
        self.assertEqual(len(vehicle["starts"]), 2)
        with self.assertRaises(LimitDenied):
            reserve_start(self.data, self.scope, self.base + timedelta(hours=3), self.zone)
        prepare_vehicle(self.data, self.scope, self.base + timedelta(days=91))
        self.assertEqual(vehicle["journal"], [])
        validate(self.data)

    def test_interval_window_survives_journal_cleanup(self):
        identifier = str(uuid4())
        trigger = {"type": "interval", "minutes": 5, "start": "22:00",
                   "end": "06:00", "weekdays": [1]}
        base = datetime(2026, 12, 8, 21, tzinfo=timezone.utc)
        reserve_start(self.data, self.scope, base, self.zone, scenario_id=identifier, trigger=trigger)
        vehicle = self.data["vehicles"][self.scope]
        self.assertEqual(vehicle["journal"][0]["scenario_id"], identifier)
        vehicle["journal"].clear()
        # Midnight is not a new window, and purging the display journal is
        # not authorization to reserve another attempt.
        with self.assertRaises(LimitDenied):
            reserve_start(self.data, self.scope, base + timedelta(hours=4), self.zone,
                          scenario_id=identifier, trigger=trigger)
        validate(self.data)

    def test_separate_vehicles(self):
        a = reserve_start(self.data, self.scope, self.base, self.zone)
        b = reserve_start(self.data, vehicle_scope("another"), self.base, self.zone)
        self.assertNotEqual(a, b)
        self.assertEqual(len(self.data["vehicles"]), 2)

    def test_local_midnight_minimum_interval(self):
        base = datetime(2026, 12, 8, 21, 30, tzinfo=timezone.utc)
        reserve_start(self.data, self.scope, base, self.zone)
        reserve_start(self.data, self.scope, base + timedelta(hours=1), self.zone)
        with self.assertRaises(LimitDenied):
            reserve_start(self.data, self.scope, base + timedelta(hours=1, minutes=45), self.zone)
        reserve_start(self.data, self.scope, base + timedelta(hours=2), self.zone)


if __name__ == "__main__":
    unittest.main(verbosity=2)
