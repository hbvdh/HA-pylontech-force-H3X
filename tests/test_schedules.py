"""Charge/discharge schedule content (PCS 40909-40931)."""
import unittest

from test_diagnostics import coordinator_module
from test_write_failures import load_platform, make_entity

# Registers 40909-40931 as read from a live FH3X5KHY1PEU: every schedule
# 08:00-09:00, discharge, 100 %, every day; schedule 4 Monday to Friday,
# charge at 50 %, 22:30-06:15.
LIVE = [
    0x0800, 0x0900, 1, 1000, 0x7F, 0,
    0x0800, 0x0900, 1, 1000, 0x7F, 0,
    0x0800, 0x0900, 1, 1000, 0x7F, 0,
    0x161E, 0x060F, 0, 500, 0b0111110,
]


class DecodeSchedulesTests(unittest.TestCase):
    def test_live_registers(self):
        values = coordinator_module.decode_schedules(LIVE)
        self.assertEqual(values["period_1_start"], "08:00")
        self.assertEqual(values["period_1_end"], "09:00")
        self.assertEqual(values["period_1_mode"], "discharge")
        self.assertEqual(values["period_1_power"], 100.0)
        self.assertEqual(values["period_1_weekdays"],
                         ["mon", "tue", "wed", "thu", "fri", "sat", "sun"])
        self.assertEqual(values["period_4_start"], "22:30")
        self.assertEqual(values["period_4_end"], "06:15")
        self.assertEqual(values["period_4_mode"], "charge")
        self.assertEqual(values["period_4_power"], 50.0)
        self.assertEqual(values["period_4_weekdays"], ["mon", "tue", "wed", "thu", "fri"])
        self.assertEqual(len(values), 20)

    def test_impossible_raw_values_become_none(self):
        regs = list(LIVE)
        regs[0] = 0x1800      # 24:00
        regs[1] = 0x083C      # 08:60
        regs[2] = 7           # unknown mode
        regs[3] = 1001        # above 100 %
        regs[4] = 0x80        # bit 7 does not exist
        values = coordinator_module.decode_schedules(regs)
        for field in ("start", "end", "mode", "power", "weekdays"):
            self.assertIsNone(values[f"period_1_{field}"], field)
        self.assertEqual(values["period_2_start"], "08:00")

    def test_block_is_read_every_five_minutes(self):
        block = coordinator_module.SCHEDULE_BLOCK
        self.assertEqual(block, (40909, 23, 2))
        self.assertEqual(coordinator_module.block_interval(block), 300)


class ScheduleAttributeTests(unittest.TestCase):
    def setUp(self):
        self.platform = load_platform("switch")
        self.description = next(
            d for d in self.platform.SWITCH_TYPES if d.key == "period_4"
        )

    def test_switch_shows_its_schedule(self):
        data = {"period_4": 1, **coordinator_module.decode_schedules(LIVE)}
        entity = make_entity(self.platform.PylontechSwitch, self.description, data, True)
        self.assertEqual(entity.extra_state_attributes, {
            "start": "22:30", "end": "06:15", "mode": "charge",
            "power_percent": 50.0,
            "weekdays": ["mon", "tue", "wed", "thu", "fri"],
        })

    def test_no_attributes_before_the_first_read(self):
        entity = make_entity(
            self.platform.PylontechSwitch, self.description, {"period_4": 0}, True
        )
        self.assertIsNone(entity.extra_state_attributes)


if __name__ == "__main__":
    unittest.main()
