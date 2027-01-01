"""Energy per day and month from the lifetime counters."""
from datetime import datetime
import json
import unittest
from zoneinfo import ZoneInfo

from test_modbus_robustness import coordinator_module

PeriodEnergy = coordinator_module.PeriodEnergy
ZONE = ZoneInfo("Europe/Amsterdam")


def at(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZONE)


class PeriodEnergyTests(unittest.TestCase):
    def setUp(self):
        self.energy = PeriodEnergy()

    def read(self, total, when, serial="SN1"):
        """One poll; returns (today, this month, must be stored)."""
        data = {} if total is None else {"total_grid_import": total}
        changed = self.energy.update(data, at(when), serial)
        return data.get("grid_import_today"), data.get("grid_import_this_month"), changed

    def crash(self):
        """Home Assistant is gone; only what was stored comes back."""
        stored = json.loads(json.dumps(self.energy.dump()))
        self.energy = PeriodEnergy()
        self.energy.load(stored)

    def test_counts_and_stores_only_at_the_start_of_a_period(self):
        self.assertEqual(self.read(2000.0, "2026-12-29 12:00"), (0, 0, True))
        self.assertEqual(self.read(2001.5, "2026-12-29 18:00"), (1.5, 1.5, False))
        self.assertEqual(self.read(2002.0, "2026-12-29 23:59:58"), (2.0, 2.0, False))
        # The energy between the last poll before and the first after midnight
        # belongs to the new day: nothing gets lost.
        self.assertEqual(self.read(2002.1, "2026-12-30 00:00:03"), (0.1, 2.1, True))
        self.assertEqual(self.read(2005.0, "2026-12-31 23:59:58")[1], 5.0)
        self.assertEqual(self.read(2005.0, "2027-01-01 00:00:03"), (0, 0, True))

    def test_crash_during_the_day_loses_nothing(self):
        self.read(2000.0, "2026-12-30 00:00:03")
        self.read(2015.0, "2026-12-30 14:00")
        self.crash()
        self.assertEqual(self.read(2016.0, "2026-12-30 14:30"), (16.0, 16.0, False))

    def test_down_around_midnight_starts_the_day_later_but_keeps_the_month(self):
        self.read(2000.0, "2026-12-29 00:00:03")
        self.crash()
        self.assertEqual(self.read(2010.0, "2026-12-30 01:00"), (0, 10.0, True))
        self.assertEqual(
            self.energy.since("total_grid_import", "today"), at("2026-12-30 01:00"))

    def test_missing_total_changes_nothing(self):
        self.read(2000.0, "2026-12-30 10:00")
        self.assertEqual(self.read(None, "2026-12-30 10:05"), (None, None, False))
        self.assertEqual(self.read(2001.0, "2026-12-30 10:10"), (1.0, 1.0, False))

    def test_float_noise_never_gives_a_negative_value(self):
        self.read(2000.0, "2026-12-30 00:00:03")
        self.crash()
        self.assertEqual(self.read(1999.9998, "2026-12-30 00:01"), (0, 0, False))
        self.assertEqual(self.read(2000.5, "2026-12-30 01:00"), (0.5, 0.5, False))

    def test_counter_reset_keeps_what_was_counted(self):
        self.read(2000.0, "2026-12-30 00:00:03")
        self.read(2010.0, "2026-12-30 10:00")
        self.assertEqual(self.read(0.5, "2026-12-30 11:00"), (10.0, 10.0, True))
        self.crash()
        self.assertEqual(self.read(1.5, "2026-12-30 12:00"), (11.0, 11.0, False))

    def test_other_h3x_starts_again(self):
        self.read(2000.0, "2026-12-30 00:00:03")
        self.read(2010.0, "2026-12-30 10:00", serial=None)
        self.assertEqual(self.read(9000.0, "2026-12-30 11:00", serial="SN2"), (0, 0, True))

    def test_clock_change_day_is_one_day(self):
        self.read(100.0, "2027-03-28 00:00:03")
        self.assertEqual(self.read(105.0, "2027-03-28 03:00:03"), (5.0, 5.0, False))
        self.assertEqual(self.read(110.0, "2027-03-28 23:59:58"), (10.0, 10.0, False))

    def test_unusable_file_is_skipped(self):
        for stored in (None, [], {"starts": 5}, {"starts": {"today": []}}, {"starts": {
            "today": {"total_grid_import": {"id": "2026-12-30", "start": "x", "since": 1}}
        }}):
            self.energy = PeriodEnergy()
            self.energy.load(stored)
            self.assertEqual(self.read(5.0, "2026-12-30 10:00"), (0, 0, True))


class CoordinatorTests(unittest.TestCase):
    def test_a_fault_here_never_loses_the_poll(self):
        coordinator = coordinator_module.PylontechCoordinator(None, "h3x.test", 502)
        coordinator.save_period_energy = lambda: 1 / 0
        data = {"total_grid_import": 5.0}
        with self.assertLogs(level="ERROR"):
            coordinator._add_period_energy(data)
        self.assertEqual(data["total_grid_import"], 5.0)


if __name__ == "__main__":
    unittest.main()
