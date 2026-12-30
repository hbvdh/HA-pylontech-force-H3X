"""Charge/discharge schedule content (PCS 40909-40931)."""
import asyncio
from datetime import time
import unittest
from unittest.mock import AsyncMock

from test_diagnostics import coordinator_module
from test_modbus_robustness import coordinator_module as write_module, modbus_response
from test_write_failures import HomeAssistantErrorStub, load_platform, make_entity

# Registers 40909-40931. Schedules 1-3 as read from a live FH3X5KHY1PEU
# (08:00-09:00, discharge, 100 %, every day); schedule 4 is a made-up example
# with other values: 22:30-06:15, charge, 50 %, Monday to Friday.
CONTENT = [
    0x0800, 0x0900, 1, 1000, 0x7F, 0,
    0x0800, 0x0900, 1, 1000, 0x7F, 0,
    0x0800, 0x0900, 1, 1000, 0x7F, 0,
    0x161E, 0x060F, 0, 500, 0b0111110,
]


class DecodeSchedulesTests(unittest.TestCase):
    def test_register_layout(self):
        values = coordinator_module.decode_schedules(CONTENT)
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
        regs = list(CONTENT)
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
        data = {"period_4": 1, **coordinator_module.decode_schedules(CONTENT)}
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


EVERY_DAY = 0x7F
MONDAY, SUNDAY, SATURDAY = 1 << 1, 1 << 0, 1 << 6


def slot(enabled, start, end, days=EVERY_DAY, mode=1, power=1000):
    def raw(text):
        hour, minute = text.split(":")
        return int(hour) << 8 | int(minute)
    return [int(enabled), raw(start), raw(end), mode, power, days]


OFF = slot(False, "08:00", "09:00")


class ConflictTests(unittest.TestCase):
    def conflict(self, first, second, number=1):
        return write_module.schedule_conflict(first + second + OFF + OFF, number)

    def test_overlap_on_a_shared_day_is_found_from_both_sides(self):
        a, b = slot(True, "08:00", "11:00"), slot(True, "10:59", "14:00")
        self.assertIn("overlap with period 2 (10:59-14:00)", self.conflict(a, b))
        self.assertIn("overlap with period 1 (08:00-11:00)", self.conflict(a, b, 2))

    def test_touching_other_day_or_off_is_no_overlap(self):
        a = slot(True, "08:00", "11:00", MONDAY)
        self.assertIsNone(self.conflict(a, slot(True, "11:00", "14:00", MONDAY)))
        self.assertIsNone(self.conflict(a, slot(True, "08:00", "11:00", SUNDAY)))
        self.assertIsNone(self.conflict(a, slot(False, "08:00", "11:00", MONDAY)))
        self.assertIsNone(self.conflict(slot(False, "08:00", "11:00"), a))

    def test_past_midnight_runs_into_the_next_day(self):
        night = slot(True, "22:00", "06:00", SUNDAY)
        self.assertIsNotNone(self.conflict(night, slot(True, "05:00", "07:00", MONDAY)))
        self.assertIsNone(self.conflict(night, slot(True, "05:00", "07:00", SUNDAY)))
        saturday = slot(True, "22:00", "06:00", SATURDAY)
        self.assertIsNotNone(self.conflict(saturday, slot(True, "05:00", "07:00", SUNDAY)))

    def test_equal_start_and_end_cannot_be_active(self):
        self.assertIn("same time", self.conflict(slot(True, "08:00", "08:00"), OFF))


class WriteScheduleTests(unittest.TestCase):
    """The coordinator against a fake H3X that really stores its registers."""

    def setUp(self):
        self.registers = {}
        self.fill(OFF, OFF, OFF, OFF)
        self.refused = False
        self.coordinator = write_module.PylontechCoordinator(None, "h3x.test", 502)
        self.coordinator.data = {}
        self.client = self.coordinator.client

        async def read(address, count, **kwargs):
            if self.refused:
                return modbus_response([], error=True)
            return modbus_response([self.registers[address + i] for i in range(count)])

        async def write(address, value, **kwargs):
            await asyncio.sleep(0)
            self.registers[address] = value
            return modbus_response([])

        self.client.read_holding_registers = AsyncMock(side_effect=read)
        self.client.write_register = AsyncMock(side_effect=write)
        self.coordinator._pace_modbus = AsyncMock()

    def fill(self, *slots):
        for index, value in enumerate(sum(slots, [])):
            self.registers[40908 + index] = value

    def write(self, number, field, value):
        return asyncio.run(self.coordinator.async_write_schedule(number, field, value))

    def test_each_field_goes_to_its_own_register(self):
        for field, value, address, raw in (
            ("start", time(22, 30), 40927, 0x161E),
            ("end", time(6, 15), 40928, 0x060F),
            ("mode", "charge", 40929, 0),
            ("power", 50.0, 40930, 500),
        ):
            before = dict(self.registers)
            self.assertIsNone(self.write(4, field, value), field)
            self.assertEqual(self.registers, {**before, address: raw})
        self.assertEqual(self.coordinator.data["period_4_start"], "22:30")
        self.assertEqual(self.coordinator._slow_values["period_4_power"], 50.0)

    def test_weekday_changes_one_bit_of_the_fresh_register(self):
        self.registers[40931] = MONDAY   # changed in the app, not in our cache
        self.coordinator.data["period_4_weekdays"] = ["fri"]
        self.assertIsNone(self.write(4, "weekdays", ("sun", True)))
        self.assertEqual(self.registers[40931], MONDAY | SUNDAY)
        self.assertEqual(self.coordinator.data["period_4_weekdays"], ["mon", "sun"])
        self.assertIsNone(self.write(4, "weekdays", ("mon", False)))
        self.assertEqual(self.registers[40931], SUNDAY)

    def test_two_weekdays_at_once_both_survive(self):
        self.registers[40931] = 0

        async def both():
            return await asyncio.gather(
                self.coordinator.async_write_schedule(4, "weekdays", ("mon", True)),
                self.coordinator.async_write_schedule(4, "weekdays", ("sun", True)),
            )

        self.assertEqual(asyncio.run(both()), [None, None])
        self.assertEqual(self.registers[40931], MONDAY | SUNDAY)

    def test_switching_on_an_overlapping_schedule_is_refused(self):
        self.fill(slot(True, "08:00", "09:00"), OFF, OFF, OFF)
        error = self.write(2, "enabled", True)
        self.assertIn("overlap with period 1", error)
        self.assertEqual(self.registers[40914], 0)
        self.client.write_register.assert_not_awaited()
        self.assertIsNone(self.write(1, "enabled", False))
        self.assertIsNone(self.write(2, "enabled", True))
        self.assertEqual(self.coordinator.data["period_2"], 1)

    def test_editing_an_active_schedule_into_an_overlap_is_refused(self):
        self.fill(slot(True, "08:00", "09:00"), slot(True, "10:00", "11:00"), OFF, OFF)
        self.assertIn("overlap", self.write(2, "start", time(8, 30)))
        self.client.write_register.assert_not_awaited()

    def test_overlap_made_in_the_app_does_not_block_power_or_mode(self):
        self.fill(slot(True, "08:00", "10:00"), slot(True, "09:00", "11:00"), OFF, OFF)
        self.assertIsNone(self.write(2, "power", 40))
        self.assertIsNone(self.write(2, "mode", "charge"))
        self.assertIn("overlap", self.write(2, "end", time(12, 0)))
        self.assertIsNone(self.write(2, "enabled", False))

    def test_unreadable_schedules_block_edits_but_not_the_switch(self):
        self.coordinator._optional_disabled.add(40909)
        self.assertIn("could not be read", self.write(4, "power", 50))
        self.client.write_register.assert_not_awaited()
        self.assertIsNone(self.write(4, "enabled", True))
        self.assertEqual(self.registers[40926], 1)
        self.assertEqual(self.coordinator.data["period_4"], 1)

    def test_unconfirmed_write_is_reported_and_not_shown(self):
        self.client.write_register = AsyncMock(return_value=modbus_response([], error=True))
        self.assertIn("did not confirm", self.write(4, "mode", "charge"))
        self.assertNotIn("period_4_mode", self.coordinator.data)

    def test_serial_number_mismatch_sends_nothing(self):
        guard = self.coordinator.identity_guard
        guard.expected = "PNABC1234567890"
        guard.observe("PNXYZ0987654321")
        self.assertTrue(guard.writes_blocked)
        self.assertIn("serial number check", self.write(4, "enabled", False))
        self.client.read_holding_registers.assert_not_awaited()
        self.client.write_register.assert_not_awaited()


class ScheduleEntityTests(unittest.TestCase):
    def entity(self, platform, cls, types, key, error=None):
        module = load_platform(platform)
        description = next(d for d in getattr(module, types) if d.key == key)
        data = coordinator_module.decode_schedules(CONTENT)
        entity = make_entity(getattr(module, cls), description, data, True)
        entity.coordinator.async_write_schedule = AsyncMock(return_value=error)
        entity.coordinator.async_update_listeners = lambda: None
        return entity

    def test_values_and_writes(self):
        entity = self.entity("time", "ScheduleTime", "TIME_TYPES", "period_4_start")
        self.assertEqual(entity.native_value, time(22, 30))
        asyncio.run(entity.async_set_value(time(23, 0)))
        entity.coordinator.async_write_schedule.assert_awaited_once_with(
            4, "start", time(23, 0))

        entity = self.entity("number", "SchedulePower", "SCHEDULE_POWER_TYPES", "period_4_power")
        self.assertEqual(entity.native_value, 50.0)
        asyncio.run(entity.async_set_native_value(80))
        entity.coordinator.async_write_schedule.assert_awaited_once_with(4, "power", 80)

        entity = self.entity("select", "ScheduleMode", "SCHEDULE_MODE_TYPES", "period_4_mode")
        self.assertEqual(entity.current_option, "Charge")
        asyncio.run(entity.async_select_option("Discharge"))
        entity.coordinator.async_write_schedule.assert_awaited_once_with(4, "mode", "discharge")

        entity = self.entity("switch", "ScheduleDaySwitch", "SCHEDULE_DAY_TYPES", "period_4_sun")
        self.assertFalse(entity.is_on)
        asyncio.run(entity.async_turn_on())
        entity.coordinator.async_write_schedule.assert_awaited_once_with(
            4, "weekdays", ("sun", True))

        entity = self.entity("switch", "PylontechSwitch", "SWITCH_TYPES", "period_4")
        asyncio.run(entity.async_turn_on())
        entity.coordinator.async_write_schedule.assert_awaited_once_with(4, "enabled", True)

    def test_an_error_reaches_the_user(self):
        entity = self.entity(
            "switch", "PylontechSwitch", "SWITCH_TYPES", "period_4", "Not sent: overlap")
        with self.assertRaisesRegex(HomeAssistantErrorStub, "Not sent: overlap"):
            asyncio.run(entity.async_turn_on())

    def test_forty_four_new_entities_all_off_by_default(self):
        descriptions = [
            *load_platform("time").TIME_TYPES,
            *load_platform("number").SCHEDULE_POWER_TYPES,
            *load_platform("select").SCHEDULE_MODE_TYPES,
            *load_platform("switch").SCHEDULE_DAY_TYPES,
        ]
        self.assertEqual(len({d.key for d in descriptions}), 44)
        self.assertFalse(any(d.entity_registry_enabled_default for d in descriptions))


if __name__ == "__main__":
    unittest.main()
