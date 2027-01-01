"""Optional reads: device info, fault bits, AC-coupled PV, grid import limit.

Run with: python -m unittest discover -s tests -v
"""
import asyncio
import struct
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from test_coordinator import (
    coordinator_module,
    put_int,
    put_float,
    valid_blocks,
    validation_module,
)


# Intervals used in these tests: static info hourly, slow blocks every 30 s.
TEST_INTERVALS = {
    "READ_IDENTITY": 3600, "READ_DEVICE_INFO_EXT": 3600, "READ_BMS_DEVICE_INFO": 3600,
    "READ_FAULT_BITS": 30, "READ_SITE_LIMIT": 30, "READ_MONITOR_EXT": 30,
    "READ_BMS_SYSTEM": 30,
    "READ_BMS_CELL_VOLTAGES": 30, "READ_BMS_CELL_TEMPERATURES": 30,
    "READ_GRID_PROFILE": 3600, "READ_EXCEPTION_CODES": 30, "READ_CLOCK": 3600,
    "READ_SCHEDULES": 30,
}
POLLS_PER_SLOW_READ = 6  # 6 polls x 5 s = 30 s
OPTIONAL_ADDRESSES = (
    30010, 30036, 0x1000, 30148, 30600, 40937, 0x1100, 0x1500, 0x1800,
    30872, 40932, 40300, 40310, 40356, 40408, 40432, 40909,
)
CELL_ADDRESSES = (0x1500, 0x1800)


def ascii_regs(text, count):
    raw = text.encode("ascii").ljust(count * 2, b"\x00")
    return list(struct.unpack(f">{count}H", raw))


def optional_blocks():
    blocks = valid_blocks()
    identity = [0] * 31
    identity[0:8] = ascii_regs("Pylontech", 8)
    identity[8:16] = ascii_regs("FH3X-5K", 8)
    identity[16:24] = ascii_regs("SN12345678", 8)
    blocks[30010] = identity
    ext = [0] * 43
    ext[0] = 5000
    ext[3:5] = [0x0100, 0x002B]     # V1.0.0.43
    ext[25:27] = [0x0100, 0x0007]   # V1.0.0.7
    blocks[30036] = ext
    bms = [0] * 31
    bms[10] = 0x0003                 # V0.3
    bms[30] = 0x0101                 # V1.1
    blocks[0x1000] = bms
    blocks[30148] = [0, 0b10, 0, 1 << 13, 0]  # fault bit 1, warning bit 13
    monitor = [0] * 60
    monitor[0] = 6                  # 30600 EPS current R 0.6 A
    put_int(monitor, 54, 0)         # 30654 AC-coupled PV R
    put_int(monitor, 56, -850)      # 30656 AC-coupled PV S
    put_int(monitor, 58, 0)         # 30658 AC-coupled PV T
    blocks[30600] = monitor
    system = [0] * 79
    system[9] = 3550                # max charge voltage 355.0 V
    system[10:12] = [0, 2500]       # max charge current 25.00 A
    system[13:15] = [0, 2500]       # max discharge current 25.00 A
    system[16], system[17] = 3301, 3288   # cell max/min mV -> delta 13
    system[18], system[19] = 37, 12       # which cell
    system[20], system[21] = 215, 198     # cell temp 21.5 / 19.8
    system[33:35] = [0, 3584]       # remaining energy 3.584 kWh
    system[24], system[25] = 10446, 10444  # module voltage 104.46 / 104.44 V
    system[54], system[55] = 3, 96  # modules, cells
    system[39:41] = [0, 2350]       # charged today 2.350 kWh
    system[41:43] = [0, 1870]       # discharged today 1.870 kWh
    system[72], system[73] = 5000, 0       # insulation 5000 kOhm, level 0
    system[74], system[75] = 231, 0xFFF6   # terminal temp 23.1 / -1.0 degC
    system[76], system[77] = 2, 5          # which terminal
    blocks[0x1100] = system
    cells = [3265] * 96
    cells[11], cells[36] = 3258, 3271   # cell 12 lowest, cell 37 highest
    blocks[0x1500] = cells
    temps = [205] * 96
    temps[4], temps[60] = 197, 0xFFF6   # 19.7 degC, cell 61 at -1.0 degC
    blocks[0x1800] = temps
    blocks[40937] = [0, 7000]
    blocks[40909] = [0x0800, 0x0900, 1, 1000, 0x7F, 0] * 3 + [0x0800, 0x0900, 1, 1000, 0x7F]
    ext[9] = 5                       # 30045 grid standard NL EN 50549-1
    blocks[30872] = [40, 108] * 5    # exception codes, as seen live
    blocks[40932] = [2026, (12 << 8) | 7, (23 << 8) | 50, (30 << 8) | 1]
    blocks[40300] = [2530, 1955, 5010, 4950, 0, 1000, 60, 6000]
    profile = [0] * 45
    profile[0], profile[1:3] = 2530, [0, 1800]          # 40310 OV1 253 V, 1.8 s
    profile[36] = 3000                                  # 40346 10-min mean 300 V
    profile[43:45] = [0, 50]                            # 40353 recovery 50 ms
    blocks[40310] = profile
    blocks[40356] = [60, 90]
    blocks[40408] = [60000, 60000, 100, 1, 0, 2, 5020, 5270, 6000, 5010, 90, 0, 60]
    blocks[40432] = [0, 1, 4980, 4910, 5000, 0, 300, 1000, 200]
    put_int(blocks[30100], 10, -840)
    put_float(blocks[30100], 12, 12.5)
    blocks[30100][17] = 0
    blocks[30100][18] = 0
    return blocks


class OptionalReadTests(unittest.IsolatedAsyncioTestCase):
    battery_details = True

    def setUp(self):
        self.coordinator = coordinator_module.PylontechCoordinator(
            None, "test", 502, battery_details=self.battery_details
        )
        self.coordinator.use_single_block_read = False
        # A running installation: the serial number is already known, so the
        # identity block keeps its normal hourly rhythm (see test_identity.py
        # for learning and mismatches).
        self.coordinator.identity_guard.expected = "SN12345678"
        self.blocks = optional_blocks()
        self.refused = set()
        self.silent = set()
        self.calls = []
        self.counts = {}
        self.counts_log = []
        self.polls = []  # optional addresses read per poll
        self.now = 0
        self.coordinator.client.read_holding_registers.side_effect = self.response
        switches = [
            patch.object(coordinator_module, name, value)
            for name, value in TEST_INTERVALS.items()
        ]
        clock = SimpleNamespace(monotonic=lambda: self.now)
        for patcher in (
            *switches,
            patch.object(coordinator_module.asyncio, "sleep", new=AsyncMock()),
            patch.object(validation_module, "time", clock),
            patch.object(coordinator_module, "time", clock),
            patch.object(validation_module._LOGGER, "warning"),
            patch.object(coordinator_module._LOGGER, "warning"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def response(self, *, address, count, **kwargs):
        self.calls.append(address)
        self.counts[address] = count
        self.counts_log.append(count)
        if address in self.silent:
            raise TimeoutError("no response")
        if address in self.refused:
            # Modbus exception reply (illegal data address), as pymodbus returns it.
            return SimpleNamespace(isError=lambda: True, registers=None)
        base = coordinator_module.cell_base_address(address)
        if base != address or base in CELL_ADDRESSES:
            # Cell blocks can be read in parts: serve the requested slice.
            offset = address - base
            regs = self.blocks[base][offset:offset + count]
            return SimpleNamespace(isError=lambda: False, registers=regs)
        return SimpleNamespace(isError=lambda: False, registers=self.blocks[address])

    def cell_reads(self, base):
        """(address, count) of every read inside one cell block."""
        return [
            (a, self.counts_log[i]) for i, a in enumerate(self.calls)
            if coordinator_module.cell_base_address(a) == base and a != 0x1100
        ]

    def set_battery(self, modules, cells_per_module=32):
        cells = modules * cells_per_module
        self.blocks[0x1100][54], self.blocks[0x1100][55] = modules, cells
        self.blocks[0x1500] = [3265 + (i % 7) for i in range(cells)]
        self.blocks[0x1800] = [200 + (i % 5) for i in range(cells)]

    async def poll(self):
        self.now += 5
        start = len(self.calls)
        try:
            data = await self.coordinator._async_update_data()
        finally:
            self.polls.append(
                [a for a in self.calls[start:]
                 if a in OPTIONAL_ADDRESSES
                 or coordinator_module.cell_base_address(a) in CELL_ADDRESSES]
            )
        self.coordinator.data = data
        return data

    async def test_identity_is_reread_after_its_interval(self):
        for _ in range(3600 // 5):
            await self.poll()
        self.assertEqual(self.calls.count(30010), 1)
        self.assertEqual(self.calls.count(0x1000), 1)
        await self.poll()
        self.assertEqual(self.calls.count(30010), 2)
        self.assertEqual(self.calls.count(30036), 2)
        self.assertEqual(self.calls.count(0x1000), 2)

    async def test_identity_is_read_once_and_builds_device_info(self):
        await self.poll()
        await self.poll()
        self.assertEqual(self.calls.count(30010), 1)
        self.assertEqual(self.calls.count(0x1000), 1)
        entry = SimpleNamespace(entry_id="e1", title="Pylontech Force H3X")
        info = self.coordinator.build_device_info(entry)
        self.assertEqual(info["model"], "FH3X-5K")
        self.assertEqual(info["serial_number"], "SN12345678")
        self.assertEqual(info["sw_version"], "PCS V1.0.0.43")
        self.assertEqual(info["hw_version"], "BMS V0.3 / HMI V1.1")
        ident = self.coordinator.device_identity
        self.assertEqual(ident["pcs_afci_firmware_version"], "V1.0.0.7")
        self.assertEqual(ident["pcs_max_output_power"], 5000)

    async def test_free_values_from_existing_main_block(self):
        data = await self.poll()
        self.assertEqual(data["third_party_meter_power"], -840)
        self.assertEqual(data["fault_code"], 0)
        self.assertEqual(data["warning_code"], 0)

    async def test_slow_values_are_read_per_interval_and_cached(self):
        for _ in range(POLLS_PER_SLOW_READ):
            data = await self.poll()
            self.assertEqual(data["acc_power_total"], -850)
            self.assertEqual(data["acc_power_s"], -850)
            self.assertEqual(data["grid_import_power_limit"], 7000)
            self.assertEqual(data["fault_bits"], 0b10)
            self.assertEqual(data["warning_bits_extended"], 0)
        self.assertEqual(self.calls.count(30600), 1)
        await self.poll()
        self.assertEqual(self.calls.count(30600), 2)

    async def test_refused_block_is_disabled_and_never_triggers_backoff(self):
        self.refused.add(30600)
        interval = self.coordinator.update_interval
        for _ in range(POLLS_PER_SLOW_READ * 5):
            data = await self.poll()
            self.assertIn("battery_soc", data)
        # three attempts, then switched off until restart
        self.assertEqual(self.calls.count(30600), coordinator_module.OPTIONAL_MAX_FAILURES)
        self.assertIn(30600, self.coordinator._optional_disabled)
        self.assertEqual(self.coordinator._bad_polls, 0)
        self.assertEqual(self.coordinator.update_interval, interval)
        # a refusal is a normal Modbus reply: no reconnect
        self.coordinator.client.close.assert_not_called()
        # other optional blocks keep working
        self.assertEqual(data["grid_import_power_limit"], 7000)

    async def test_ok_reads_log_at_debug_and_failures_at_warning(self):
        self.refused.add(40937)
        with patch.object(coordinator_module._LOGGER, "debug") as debug, \
                patch.object(coordinator_module._LOGGER, "warning") as warning:
            await self.poll()
        ok = [c for c in debug.call_args_list if "OK in" in c.args[0]]
        failed = [c for c in warning.call_args_list if "FAILED" in c.args[0]]
        self.assertTrue(ok)
        self.assertFalse(any("OK in" in c.args[0] for c in warning.call_args_list))
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0].args[1], 40937)

    async def test_optional_reads_skipped_when_a_normal_read_failed(self):
        self.refused.add(30183)  # normal read fails this poll
        await self.poll()
        self.assertNotIn(30010, self.calls)
        self.assertNotIn(30148, self.calls)
        self.refused.discard(30183)
        await self.poll()
        self.assertIn(30010, self.calls)

    async def test_master_switch_disables_all_optional_reads(self):
        with patch.object(coordinator_module, "ENABLE_OPTIONAL_READS", False):
            for _ in range(POLLS_PER_SLOW_READ):
                await self.poll()
        for address in OPTIONAL_ADDRESSES:
            self.assertNotIn(address, self.calls)

    async def test_unanswered_block_is_paused_then_retried(self):
        pause = coordinator_module.OPTIONAL_PAUSE_S
        self.silent.add(30600)
        for _ in range(POLLS_PER_SLOW_READ * 3):
            data = await self.poll()
        self.assertEqual(self.calls.count(30600), 1)
        self.assertNotIn(30600, self.coordinator._optional_disabled)
        self.assertEqual(self.coordinator._bad_polls, 0)
        self.assertIn("battery_soc", data)
        # still paused just before the pause ends
        while self.now + 5 < 5 + pause:
            await self.poll()
        self.assertEqual(self.calls.count(30600), 1)
        # one new attempt after the pause; it answers, normal interval resumes
        self.silent.discard(30600)
        data = await self.poll()
        self.assertEqual(self.calls.count(30600), 2)
        self.assertEqual(data["acc_power_total"], -850)
        for _ in range(POLLS_PER_SLOW_READ):
            await self.poll()
        self.assertEqual(self.calls.count(30600), 3)

    async def test_paused_block_drops_its_cached_values(self):
        data = await self.poll()
        self.assertEqual(data["fault_bits"], 0b10)
        self.assertEqual(data["firmware_update_state"], 0)
        self.silent.add(30148)
        for _ in range(POLLS_PER_SLOW_READ):
            data = await self.poll()
        self.assertEqual(self.calls.count(30148), 2)
        self.assertNotIn("fault_bits", data)
        self.assertNotIn("warning_bits", data)
        self.assertNotIn("firmware_update_state", data)
        # other blocks keep their values
        self.assertEqual(data["grid_import_power_limit"], 7000)

    async def test_disabled_block_drops_its_cached_values(self):
        data = await self.poll()
        self.assertEqual(data["grid_import_power_limit"], 7000)
        self.refused.add(40937)
        for _ in range(POLLS_PER_SLOW_READ * coordinator_module.OPTIONAL_MAX_FAILURES):
            data = await self.poll()
        self.assertIn(40937, self.coordinator._optional_disabled)
        self.assertNotIn("grid_import_power_limit", data)
        self.assertEqual(data["fault_bits"], 0b10)

    async def test_eps_current_is_decoded_from_its_own_block(self):
        self.blocks[30600][27] = 1           # 30627: extended fault bit 0
        self.blocks[30600][29] = 1 << 2      # 30629: extended warning bit 2
        data = await self.poll()
        self.assertEqual(data["fault_bits_extended"], 1)
        self.assertEqual(data["warning_bits_extended"], 4)
        self.assertEqual(data["acc_power_s"], -850)
        self.assertAlmostEqual(data["eps_current_r"], 0.6, places=3)
        self.assertEqual(data["eps_current_s"], 0)
        self.assertIn(30600, self.calls)

    async def test_eps_current_out_of_range_is_rejected(self):
        self.blocks[30600][0] = 5000
        data = await self.poll()
        self.assertNotIn("eps_current_r", data)
        self.assertEqual(data["grid_import_power_limit"], 7000)

    async def test_bms_system_block_is_decoded(self):
        data = await self.poll()
        self.assertIn(0x1100, self.calls)
        self.assertEqual(data["bms_cell_voltage_delta"], 13)
        self.assertEqual(data["bms_cell_voltage_max_cell"], 37)
        self.assertAlmostEqual(data["bms_cell_temperature_max"], 21.5, places=3)
        self.assertAlmostEqual(data["bms_max_charge_current"], 25.0, places=3)
        self.assertAlmostEqual(data["bms_max_discharge_current"], 25.0, places=3)
        self.assertAlmostEqual(data["bms_remaining_energy"], 3.584, places=3)
        self.assertEqual(data["bms_cell_count"], 96)
        self.assertAlmostEqual(data["bms_module_voltage_max"], 104.46, places=3)
        self.assertEqual(data["bms_error_code_1"], 0)
        self.assertEqual(data["bms_insulation_resistance"], 5000)
        self.assertEqual(data["bms_insulation_error_level"], 0)
        self.assertAlmostEqual(data["bms_terminal_temperature_max"], 23.1, places=3)
        self.assertAlmostEqual(data["bms_terminal_temperature_min"], -1.0, places=3)
        self.assertEqual(data["bms_terminal_temperature_max_channel"], 2)
        self.assertEqual(data["bms_terminal_temperature_min_channel"], 5)
        # daily counters need one confirming poll, like every counter
        self.assertNotIn("bms_charge_energy_today", data)
        data = await self.poll()
        self.assertAlmostEqual(data["bms_charge_energy_today"], 2.35, places=3)
        self.assertAlmostEqual(data["bms_discharge_energy_today"], 1.87, places=3)
        # the per-poll pile values are not overwritten by the system block
        self.assertEqual(data["bms_soc"], self.blocks[5123][4])

    async def test_unfilled_terminal_and_insulation_registers_stay_unknown(self):
        self.blocks[0x1100][72:78] = [0] * 6
        data = await self.poll()
        self.assertIn("bms_cell_voltage_delta", data)
        for key in ("bms_terminal_temperature_max", "bms_terminal_temperature_min",
                    "bms_terminal_temperature_max_channel",
                    "bms_terminal_temperature_min_channel",
                    "bms_insulation_resistance", "bms_insulation_error_level"):
            self.assertNotIn(key, data)

    def test_insulation_fault_with_error_level_is_shown(self):
        regs = list(self.blocks[0x1100])
        regs[72], regs[73] = 0, 2
        values = coordinator_module.decode_bms_system(regs)
        self.assertEqual(values["bms_insulation_resistance"], 0)
        self.assertEqual(values["bms_insulation_error_level"], 2)

    async def test_bms_system_read_after_normal_bms_read(self):
        await self.poll()
        self.assertLess(self.calls.index(5123), self.calls.index(0x1100))

    async def test_single_refusal_keeps_the_cached_value(self):
        await self.poll()
        self.refused.add(40937)
        for _ in range(POLLS_PER_SLOW_READ):
            data = await self.poll()
        self.assertEqual(self.calls.count(40937), 2)
        self.assertEqual(data["grid_import_power_limit"], 7000)

    async def test_blocks_have_their_own_interval(self):
        with patch.object(coordinator_module, "READ_SITE_LIMIT", 300):
            for _ in range(300 // 5):
                await self.poll()
        self.assertEqual(self.calls.count(30148), 10)
        self.assertEqual(self.calls.count(40937), 1)

    async def test_each_block_can_be_switched_off(self):
        with patch.object(coordinator_module, "READ_MONITOR_EXT", 0), \
                patch.object(coordinator_module, "READ_BMS_DEVICE_INFO", 0):
            for _ in range(POLLS_PER_SLOW_READ + 1):
                await self.poll()
        self.assertNotIn(30600, self.calls)
        self.assertNotIn(0x1000, self.calls)
        self.assertIn(30148, self.calls)
        self.assertIn(40937, self.calls)
        self.assertIn(30010, self.calls)


    async def test_cell_voltages_are_decoded_with_count_from_0x1100(self):
        for _ in range(3):
            data = await self.poll()
        self.assertEqual(self.counts[0x1500], 96)
        self.assertEqual(len(data["bms_cell_voltages"]), 96)
        self.assertEqual(data["bms_cell_voltages"][11], 3.258)
        self.assertEqual(data["bms_cell_voltages"][36], 3.271)
        self.assertAlmostEqual(data["bms_cell_voltage_avg"], 3.265, places=3)

    async def test_cell_temperatures_are_signed(self):
        # The daily BMS counters are confirmed first: one extra 0x1100 read.
        for _ in range(4):
            data = await self.poll()
        self.assertEqual(self.counts[0x1800], 96)
        self.assertEqual(data["bms_cell_temperatures"][4], 19.7)
        self.assertEqual(data["bms_cell_temperatures"][60], -1.0)

    async def test_cell_blocks_never_share_a_poll_with_another_optional_read(self):
        for _ in range(POLLS_PER_SLOW_READ * 4):
            await self.poll()
        self.assertGreaterEqual(self.calls.count(0x1500), 2)
        self.assertGreaterEqual(self.calls.count(0x1800), 2)
        for reads in self.polls:
            if any(coordinator_module.cell_base_address(a) in CELL_ADDRESSES
                   for a in reads):
                self.assertEqual(len(reads), 1, reads)

    async def test_cell_blocks_need_the_bms_system_block(self):
        with patch.object(coordinator_module, "READ_BMS_SYSTEM", 0):
            for _ in range(POLLS_PER_SLOW_READ):
                await self.poll()
            self.assertFalse(self.coordinator.bms_cell_voltages_enabled)
        for address in CELL_ADDRESSES:
            self.assertNotIn(address, self.calls)

    async def test_cell_count_stays_known_while_0x1100_is_paused(self):
        for _ in range(3):
            await self.poll()
        self.silent.add(0x1100)
        for _ in range(POLLS_PER_SLOW_READ * 2):
            data = await self.poll()
        self.assertNotIn("bms_cell_count", data)
        self.assertGreaterEqual(self.calls.count(0x1500), 2)
        self.assertIn("bms_cell_voltages", data)

    async def test_implausible_cell_value_is_a_failure_not_a_value(self):
        self.blocks[0x1500][5] = 0
        for _ in range(3):
            data = await self.poll()
        self.assertIn(0x1500, self.calls)
        self.assertNotIn("bms_cell_voltages", data)
        self.assertEqual(self.coordinator._optional_failures[0x1500], 1)
        self.assertNotIn(0x1500, self.coordinator._optional_disabled)

    def test_cell_parts_follow_whole_modules(self):
        parts = coordinator_module.cell_parts
        self.assertEqual(parts(96, 3), [(0, 96)])
        self.assertEqual(parts(128, 4), [(0, 96), (96, 32)])
        self.assertEqual(parts(224, 7), [(0, 96), (96, 96), (192, 32)])
        # unknown or uneven module count: plain 120-register parts
        self.assertEqual(parts(128, None), [(0, 120), (120, 8)])
        self.assertEqual(parts(130, 4), [(0, 120), (120, 10)])

    async def test_four_modules_are_read_in_two_parts_and_combined(self):
        self.set_battery(4)
        for _ in range(8):
            data = await self.poll()
        self.assertEqual(self.cell_reads(0x1500)[:2], [(0x1500, 96), (0x1500 + 96, 32)])
        self.assertEqual(data["bms_cell_voltages"],
                         [round(r * 0.001, 3) for r in self.blocks[0x1500]])
        self.assertEqual(len(data["bms_cell_temperatures"]), 128)
        self.assertEqual(data["bms_cell_temperatures"][127], 20.2)

    async def test_seven_modules_are_read_in_three_parts(self):
        self.set_battery(7)
        for _ in range(14):
            data = await self.poll()
        self.assertEqual(
            self.cell_reads(0x1500)[:3],
            [(0x1500, 96), (0x1500 + 96, 96), (0x1500 + 192, 32)],
        )
        self.assertEqual(len(data["bms_cell_voltages"]), 224)
        self.assertEqual(len(data["bms_cell_temperatures"]), 224)
        # never two cell parts (or another optional read) in one poll
        for reads in self.polls:
            if any(coordinator_module.cell_base_address(a) in CELL_ADDRESSES
                   for a in reads):
                self.assertEqual(len(reads), 1, reads)

    async def test_values_wait_for_all_parts(self):
        self.set_battery(4)
        self.silent.add(0x1500 + 96)
        for _ in range(8):
            data = await self.poll()
        self.assertIn(0x1500, self.calls)
        self.assertNotIn("bms_cell_voltages", data)

    async def test_failing_part_drops_published_cells(self):
        self.set_battery(4)
        for _ in range(8):
            data = await self.poll()
        self.assertIn("bms_cell_voltages", data)
        self.silent.add(0x1500 + 96)
        for _ in range(POLLS_PER_SLOW_READ * 2):
            data = await self.poll()
        self.assertNotIn("bms_cell_voltages", data)

    async def fresh_cells_after(self, polls):
        """Run polls with new cell values each poll; polls since last change."""
        previous, last_change, data = None, None, {}
        for n in range(polls):
            self.blocks[0x1500] = [3200 + (n % 50) + (i % 3) for i in range(128)]
            self.blocks[0x1800] = [150 + (n % 40) for _ in range(128)]
            data = await self.poll()
            cells = data.get("bms_cell_voltages")
            if cells is not None and cells != previous:
                last_change = n
            previous = cells
        return data, (None if last_change is None else polls - 1 - last_change)

    async def test_parts_that_drifted_apart_are_pulled_back_together(self):
        # Seen live: each part kept its own schedule, so delays by other
        # optional reads made their distance wander until it passed 120 s.
        # From then on the parts were never combined again and the old cell
        # values stayed on screen for hours. Simulate that distance directly.
        # Live the cell interval (15 min) is far longer than the 120 s within
        # which the parts must be read; use 10 min here as well.
        original = self.coordinator._interval
        def interval(block):
            if coordinator_module.cell_base_address(block[0]) in CELL_ADDRESSES:
                return 600 if original(block) > 0 else 0
            return original(block)
        self.coordinator._interval = interval
        self.set_battery(4)
        await self.fresh_cells_after(8)
        self.coordinator._optional_next_read[0x1500 + 96] = self.now + 200
        data, age = await self.fresh_cells_after(600)   # 50 min, 5 rounds
        self.assertIsNotNone(age, "cell voltages never updated again")
        self.assertLessEqual(age, 600 // 5 + 4)       # within one round

    async def test_cells_stay_fresh_over_many_rounds(self):
        self.set_battery(4)
        data, age = await self.fresh_cells_after(600)
        self.assertIsNotNone(age)
        self.assertLessEqual(age, 2 * POLLS_PER_SLOW_READ)
        self.assertEqual(len(data["bms_cell_temperatures"]), 128)

    async def test_round_that_cannot_be_combined_drops_old_cells(self):
        self.set_battery(4)
        for _ in range(8):
            data = await self.poll()
        self.assertIn("bms_cell_voltages", data)
        # make the parts impossible to combine: drop the first part's data
        self.coordinator._cell_parts[0x1500].clear()
        self.coordinator._optional_next_read[0x1500] = 10**12   # never again
        self.coordinator._optional_next_read[0x1500 + 96] = 0
        data = await self.poll()
        self.assertNotIn("bms_cell_voltages", data)

    async def test_old_cells_expire_when_no_round_completes(self):
        self.set_battery(4)
        for _ in range(8):
            data = await self.poll()
        self.assertIn("bms_cell_voltages", data)
        for address in (0x1500, 0x1500 + 96):
            self.coordinator._optional_next_read[address] = 10**12
        for _ in range(4 * POLLS_PER_SLOW_READ + 30):
            data = await self.poll()
        self.assertNotIn("bms_cell_voltages", data)

    async def test_grid_profile_is_read_in_its_register_ranges(self):
        data = await self.poll()
        for address, count in ((40300, 8), (40310, 45), (40356, 2),
                               (40408, 13), (40432, 9)):
            self.assertEqual(self.counts[address], count, address)
        p = "grid_profile_"
        self.assertEqual(data[p + "first_connect_voltage_max_v"], 253.0)
        self.assertEqual(data[p + "first_connect_ramp_pct_per_min"], 600.0)
        self.assertEqual(data[p + "overvoltage_1_v"], 253.0)
        self.assertEqual(data[p + "overvoltage_1_trip_ms"], 1800)
        self.assertEqual(data[p + "voltage_10min_mean_v"], 300.0)
        self.assertEqual(data[p + "reconnect_check_time_ms"], 50)
        self.assertEqual(data[p + "reconnect_delay_s"], 60)
        self.assertEqual(data[p + "reconnect_ramp_pct_per_min"], 9.0)
        self.assertEqual(data[p + "power_increase_rate_pct_per_min"], 6000.0)
        self.assertEqual(data[p + "overfrequency_response"], "on")
        self.assertEqual(data[p + "overfrequency_response_mode"], "no hysteresis")
        self.assertEqual(data[p + "overfrequency_response_start_hz"], 50.2)
        self.assertEqual(data[p + "overfrequency_drop_rate_pct_per_min"], 600.0)
        self.assertEqual(data[p + "underfrequency_response"], "off")
        self.assertEqual(data[p + "underfrequency_response_mode"], "hysteresis")
        self.assertEqual(data[p + "underfrequency_decrease_rate_pct_per_min"], 20.0)
        self.assertEqual(self.coordinator.device_identity["pcs_safety_type"], 5)

    async def test_exception_codes_are_read(self):
        data = await self.poll()
        self.assertEqual(data["exception_codes"], [40, 108] * 5)

    async def test_clock_drift_against_local_time(self):
        from datetime import datetime, timezone
        fixed = datetime(2026, 12, 7, 23, 50, 0, tzinfo=timezone.utc)
        self.coordinator._local_now = lambda: fixed
        data = await self.poll()
        self.assertEqual(data["clock_drift"], 30)       # inverter 30 s ahead
        self.assertEqual(data["inverter_clock"], "2026-12-07T23:50:30")

    async def test_impossible_clock_is_a_failed_read(self):
        self.blocks[40932] = [2026, (13 << 8) | 7, 0, 0]   # month 13
        data = await self.poll()
        self.assertNotIn("clock_drift", data)
        self.assertEqual(self.coordinator._optional_failures[40932], 1)

    async def test_too_many_cells_are_skipped(self):
        self.blocks[0x1100][55] = 800
        with patch.object(coordinator_module._LOGGER, "warning") as warning:
            for _ in range(POLLS_PER_SLOW_READ * 2):
                await self.poll()
        self.assertEqual(self.cell_reads(0x1500), [])
        self.assertEqual(self.cell_reads(0x1800), [])
        skipped = [c for c in warning.call_args_list if "not supported" in c.args[0]]
        self.assertEqual(len(skipped), 1)

    async def test_cell_parts_follow_the_battery_option(self):
        self.coordinator.battery_details = False
        self.assertEqual(self.coordinator._interval((0x1500 + 96, 32, 1)), 0)
        self.coordinator.battery_details = True
        self.assertEqual(self.coordinator._interval((0x1500 + 96, 32, 1)), 30)

    async def test_cell_temperatures_can_be_off_while_voltages_are_on(self):
        with patch.object(coordinator_module, "READ_BMS_CELL_TEMPERATURES", 0):
            for _ in range(POLLS_PER_SLOW_READ * 2):
                await self.poll()
            self.assertTrue(self.coordinator.bms_cell_voltages_enabled)
            self.assertFalse(self.coordinator.bms_cell_temperatures_enabled)
        self.assertIn(0x1500, self.calls)
        self.assertNotIn(0x1800, self.calls)


    async def _cancel_like_pymodbus(self):
        """What pymodbus does when the awaiting task is cancelled."""
        asyncio.current_task().cancel()
        try:
            await asyncio.get_running_loop().create_future()
        except asyncio.CancelledError as exc:
            raise coordinator_module.ModbusException(
                "Request cancelled outside library."
            ) from exc

    async def test_cancelled_normal_read_stops_without_retry_or_warning(self):
        async def response(*, address, count, **kwargs):
            self.calls.append(address)
            if address == 30100:
                await self._cancel_like_pymodbus()
            return SimpleNamespace(isError=lambda: False, registers=self.blocks[address])

        self.coordinator.client.read_holding_registers.side_effect = response
        with patch.object(coordinator_module._LOGGER, "warning") as warning:
            with self.assertRaises(asyncio.CancelledError):
                await self.coordinator._async_update_data()
        self.assertEqual(self.calls.count(30100), 1)
        warning.assert_not_called()
        self.assertEqual(self.coordinator._bad_polls, 0)

    async def test_cancelled_optional_read_is_no_failure_and_no_pause(self):
        async def response(*, address, count, **kwargs):
            self.calls.append(address)
            if address == 0x1100:
                await self._cancel_like_pymodbus()
            return SimpleNamespace(isError=lambda: False, registers=self.blocks[address])

        self.coordinator.client.read_holding_registers.side_effect = response
        with patch.object(coordinator_module._LOGGER, "warning") as warning:
            with self.assertRaises(asyncio.CancelledError):
                await self.coordinator._async_update_data()
        failed = [c for c in warning.call_args_list if "FAILED" in c.args[0]]
        self.assertEqual(failed, [])
        self.assertEqual(self.coordinator._optional_failures.get(0x1100, 0), 0)


class DefaultsTests(unittest.IsolatedAsyncioTestCase):
    def test_default_intervals(self):
        self.assertEqual(coordinator_module.READ_IDENTITY, 3600)
        self.assertEqual(coordinator_module.READ_DEVICE_INFO_EXT, 3600)
        self.assertEqual(coordinator_module.READ_BMS_DEVICE_INFO, 3600)
        self.assertEqual(coordinator_module.READ_FAULT_BITS, 300)
        self.assertEqual(coordinator_module.READ_SITE_LIMIT, 300)
        self.assertEqual(coordinator_module.READ_MONITOR_EXT, 300)
        self.assertEqual(coordinator_module.READ_BMS_SYSTEM, 300)
        self.assertEqual(coordinator_module.READ_BMS_CELL_VOLTAGES, 900)
        self.assertEqual(coordinator_module.READ_BMS_CELL_TEMPERATURES, 900)

    async def test_monitor_ext_reads_from_block_start(self):
        coordinator = coordinator_module.PylontechCoordinator(None, "test", 502)
        coordinator.use_single_block_read = False
        blocks = valid_blocks()
        calls = []

        blocks[30600] = [0] * 60

        async def response(*, address, count, **kwargs):
            calls.append(address)
            if address == 30600:
                calls.append(("count", count))
            return SimpleNamespace(isError=lambda: False, registers=blocks[address])

        coordinator.client.read_holding_registers.side_effect = response
        with patch.object(coordinator_module.asyncio, "sleep", new=AsyncMock()), \
                patch.object(coordinator_module._LOGGER, "warning"):
            for _ in range(POLLS_PER_SLOW_READ):
                await coordinator._async_update_data()
        self.assertIn(30600, calls)
        self.assertIn(("count", 60), calls)
        self.assertNotIn(30626, calls)
        self.assertIn(30148, calls)
        self.assertIn(40937, calls)


class AlarmDecodeTests(unittest.TestCase):
    def test_bits_to_names(self):
        import importlib.util
        from pathlib import Path

        path = Path(__file__).resolve().parents[1] / "custom_components" / "pylon_fh3x" / "alarms.py"
        spec = importlib.util.spec_from_file_location("alarms_under_test", path)
        alarms = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(alarms)
        data = {"fault_bits": 0b10, "fault_bits_extended": 0b1}
        bits = alarms.combined_bits(data, "fault_bits")
        self.assertEqual(
            alarms.active_issues(bits, alarms.PCS_FAULTS),
            ["Current sensor fault", "Meter communication fault"],
        )
        self.assertEqual(alarms.issues_state([]), "None")
        self.assertEqual(alarms.active_issues(1 << 3, alarms.PCS_WARNINGS), ["Unknown bit 3"])
        self.assertIsNone(alarms.combined_bits({}, "fault_bits"))


if __name__ == "__main__":
    unittest.main()


class BatteryDetailsOffTests(OptionalReadTests):
    """Default of the Configure option: extended battery statistics off."""

    battery_details = False

    def test_default_is_off(self):
        coordinator = coordinator_module.PylontechCoordinator(None, "test", 502)
        self.assertFalse(coordinator.battery_details)
        self.assertFalse(coordinator.bms_system_enabled)
        self.assertFalse(coordinator.bms_cell_voltages_enabled)
        self.assertFalse(coordinator.bms_cell_temperatures_enabled)

    async def test_battery_blocks_are_never_read(self):
        for _ in range(4):
            self.now += 1000
            await self.coordinator._async_update_data()
        for address in (0x1100, 0x1500, 0x1800):
            self.assertNotIn(address, self.calls)
        # The other optional blocks are still read.
        self.assertIn(30148, self.calls)

    # Inherited tests that need the battery blocks do not apply here.
    test_bms_system_block_is_decoded = None
    test_bms_system_read_after_normal_bms_read = None
    test_unfilled_terminal_and_insulation_registers_stay_unknown = None
    test_cell_temperatures_are_signed = None
    test_cell_voltages_are_decoded_with_count_from_0x1100 = None
    test_cancelled_optional_read_is_no_failure_and_no_pause = None
    test_cell_blocks_never_share_a_poll_with_another_optional_read = None
    test_cell_count_stays_known_while_0x1100_is_paused = None
    test_cell_temperatures_can_be_off_while_voltages_are_on = None
    test_implausible_cell_value_is_a_failure_not_a_value = None
    test_four_modules_are_read_in_two_parts_and_combined = None
    test_seven_modules_are_read_in_three_parts = None
    test_values_wait_for_all_parts = None
    test_failing_part_drops_published_cells = None
    test_too_many_cells_are_skipped = None
    test_parts_that_drifted_apart_are_pulled_back_together = None
    test_cells_stay_fresh_over_many_rounds = None
    test_round_that_cannot_be_combined_drops_old_cells = None
    test_old_cells_expire_when_no_round_completes = None
