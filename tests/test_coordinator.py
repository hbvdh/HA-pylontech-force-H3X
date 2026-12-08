"""Exercise real Modbus decoding with a fake transport, without a running HA host.

Run with: python -m unittest discover -s tests -v
"""
import importlib
from pathlib import Path
import struct
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch


class FakeModbusClient:
    """Simulate a reconnectable Modbus client without physical hardware."""

    def __init__(self, **kwargs):
        self.connected = True
        self.read_holding_registers = AsyncMock()
        self.connect = AsyncMock(side_effect=self._connect)
        self.close = MagicMock(side_effect=self._close)

    async def _connect(self):
        self.connected = True
        return True

    def _close(self):
        self.connected = False


class CoordinatorStub:
    def __init__(self, *args, **kwargs):
        self.data = {}
        self.update_interval = kwargs.get("update_interval")


class UpdateFailed(Exception):
    pass


def load_coordinator():
    """Stub framework imports only; run the integration's actual coordinator."""
    modules = {}
    for name in (
        "pymodbus", "pymodbus.client", "pymodbus.exceptions",
        "homeassistant", "homeassistant.core", "homeassistant.helpers",
        "homeassistant.helpers.update_coordinator", "fh3x_under_test",
    ):
        modules[name] = ModuleType(name)
    modules["pymodbus.client"].AsyncModbusTcpClient = FakeModbusClient
    modules["pymodbus.exceptions"].ModbusException = type("ModbusException", (Exception,), {})
    modules["homeassistant.core"].HomeAssistant = object
    framework = modules["homeassistant.helpers.update_coordinator"]
    framework.DataUpdateCoordinator = CoordinatorStub
    framework.UpdateFailed = UpdateFailed
    modules["fh3x_under_test"].__path__ = [str(
        Path(__file__).resolve().parents[1] / "custom_components" / "pylon_fh3x"
    )]
    with patch.dict(sys.modules, modules):
        return (importlib.import_module("fh3x_under_test.coordinator"),
                importlib.import_module("fh3x_under_test.validation"))


coordinator_module, validation_module = load_coordinator()


def put_int(registers, offset, value):
    registers[offset:offset + 2] = struct.unpack(">HH", struct.pack(">i", value))


def put_float(registers, offset, value):
    registers[offset:offset + 2] = struct.unpack(">HH", struct.pack(">f", value))


def valid_blocks():
    """One normal sample, with unused register words left at zero."""
    blocks = {30100: [0] * 48, 30183: [0] * 9, 30156: [0] * 30,
              40400: [0] * 3, 40848: [0], 40901: [0] * 26, 5123: [0] * 30}
    main = blocks[30100]
    put_int(main, 0, 3000)
    put_int(main, 8, -1000)
    main[15] = 1
    main[19:25] = [4000, 30, 4000, 30, 0, 0]
    put_int(main, 27, 2400)
    put_float(main, 29, 1000)
    main[31:37] = [2300, 43, 2300, 43, 2300, 43]
    main[40], main[46], main[47] = 5000, 300, 350
    battery = blocks[30156]
    for offset in (0, 2, 18, 20):
        put_float(battery, offset, 1000)
    battery[5], battery[8], battery[9], battery[26] = 2, 4000, 25, 50
    battery[4] = 1                  # 30160 grid-tied
    main[42] = 4200                 # 30142 isolation 4200 kOhm
    put_int(battery, 6, 1000)
    blocks[5123][0:6] = [4000, 0, 0, 250, 50, 100]
    blocks[5123][13:15] = [3350, 3300]
    blocks[5123][29] = 100
    return blocks


class CoordinatorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.coordinator = coordinator_module.PylontechCoordinator(None, "test", 502)
        self.coordinator.use_single_block_read = False
        self.blocks = valid_blocks()
        self.now = 0
        self.coordinator.client.read_holding_registers.side_effect = self.response
        for patcher in (
            patch.object(coordinator_module.asyncio, "sleep", new=AsyncMock()),
            patch.object(validation_module, "time", SimpleNamespace(monotonic=lambda: self.now)),
            patch.object(validation_module._LOGGER, "warning"),
            patch.object(coordinator_module._LOGGER, "warning"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def response(self, *, address, count, **kwargs):
        return SimpleNamespace(isError=lambda: False, registers=self.blocks[address])

    async def poll(self):
        self.now += 5
        data = await self.coordinator._async_update_data()
        self.coordinator.data = data
        return data

    async def test_grid_mode_and_isolation_come_from_the_normal_poll(self):
        data = await self.poll()
        self.assertEqual(data["grid_mode"], 1)
        self.assertEqual(data["isolation_resistance"], 4200)
        self.blocks[30156][4] = 2   # backup
        self.assertEqual((await self.poll())["grid_mode"], 2)

    async def test_health_values_and_masks_come_from_the_normal_poll(self):
        main, battery = self.blocks[30100], self.blocks[30156]
        main[41] = 4851                                  # 30141 bus 485.1 V
        main[43] = 0x10000 - 7                           # 30143 DCI -7 mA
        main[44] = 10                                    # 30144 GFCI 10 mA
        main[45] = 0x10000 - 12                          # 30145 N-PE -1.2 V
        battery[10], battery[11], battery[12] = 0x00AA, 0, 1   # 30166-30168
        data = await self.poll()
        self.assertAlmostEqual(data["dc_bus_voltage"], 485.1, places=3)
        self.assertEqual(data["dc_injection_current"], -7)
        self.assertEqual(data["leakage_current"], 10)
        self.assertAlmostEqual(data["n_pe_voltage"], -1.2, places=3)
        self.assertEqual(data["charge_forbidden_mask"], 0x00AA)
        self.assertEqual(data["discharge_forbidden_mask"], 0)
        self.assertEqual(data["forced_charge_request"], 1)

    async def test_impossible_health_values_are_rejected_alone(self):
        self.blocks[30100][41] = 60000                   # 6000 V bus
        data = await self.poll()
        self.assertNotIn("dc_bus_voltage", data)
        self.assertEqual(data["battery_soc"], 50)

    async def test_impossible_battery_power_never_reaches_ha_data(self):
        put_int(self.blocks[30156], 6, 700_000_000)
        data = await self.poll()
        self.assertIsNone(data.get("battery_power"))
        self.assertEqual(data["battery_soc"], 50)

    async def test_eps_values_are_decoded(self):
        battery = self.blocks[30156]
        battery[14], battery[15] = 2301, 5001          # 30170, 30171
        put_int(battery, 16, -1200)                     # 30172
        put_float(battery, 24, 12.5)                    # 30180
        self.blocks[40901][3] = 1                       # 40904
        first = await self.poll()
        # like every energy counter, the first value needs a confirming sample
        self.assertNotIn("eps_output_energy", first)
        data = await self.poll()
        self.assertAlmostEqual(data["eps_voltage"], 230.1, places=3)
        self.assertAlmostEqual(data["eps_frequency"], 50.01, places=3)
        self.assertEqual(data["eps_power"], -1200)
        self.assertAlmostEqual(data["eps_output_energy"], 12.5, places=3)
        self.assertEqual(data["eps_enable"], 1)

    async def test_impossible_eps_values_are_rejected(self):
        battery = self.blocks[30156]
        battery[14], battery[15] = 9000, 9000
        self.blocks[40901][3] = 7
        data = await self.poll()
        self.assertNotIn("eps_voltage", data)
        self.assertNotIn("eps_frequency", data)
        self.assertNotIn("eps_enable", data)
        self.assertEqual(data["battery_soc"], 50)

    async def test_corrupt_sources_cannot_cancel_into_valid_load(self):
        put_int(self.blocks[30100], 0, 700_000_000)
        put_int(self.blocks[30100], 8, -699_999_000)
        data = await self.poll()
        self.assertIsNone(data.get("load_power"))

    async def test_short_response_is_rejected_before_decoding(self):
        self.blocks[30156] = [0] * 8
        self.assertIsNone(await self.coordinator.safe_read(30156, 30, 2))

    async def test_all_direct_power_registers_reject_both_signs_of_spikes(self):
        for address, offset, key in (
            (30100, 0, "ac_total_power"), (30100, 8, "grid_total_power"),
            (30100, 27, "pv_total_power"), (30156, 6, "battery_power"),
            (30156, 16, "eps_power"), (30183, 3, "grid_power_r"),
            (30183, 5, "grid_power_s"), (30183, 7, "grid_power_t"),
        ):
            for value in (700_000_000, -700_000_000, 2**31 - 1, -(2**31)):
                with self.subTest(key=key, value=value):
                    self.blocks = valid_blocks()
                    put_int(self.blocks[address], offset, value)
                    self.assertIsNone((await self.poll()).get(key))

    async def test_pv_total_spike_over_10kw_rejected_after_retry(self):
        for spike in (15_000, 21_000):
            with self.subTest(spike=spike):
                self.blocks = valid_blocks()
                put_int(self.blocks[30100], 27, spike)
                data = await self.poll()
                self.assertNotIn("pv_total_power", data)
                self.assertEqual(data["pv1_voltage"], 400.0)
                self.assertEqual(data["ac_total_power"], 3000)

    async def test_pv_total_10kw_boundary_is_allowed(self):
        self.blocks = valid_blocks()
        put_int(self.blocks[30100], 27, 10_000)
        data = await self.poll()
        self.assertEqual(data["pv_total_power"], 10_000)

    async def test_pv_total_spike_recovers_with_clean_second_read(self):
        self.blocks = valid_blocks()
        bad = list(self.blocks[30100])
        put_int(bad, 27, 20_000)
        good = list(self.blocks[30100])
        original = self.coordinator.safe_read
        reads = 0

        async def read(address, count, slave):
            nonlocal reads
            if address == 30100:
                reads += 1
                return bad if reads == 1 else good
            return await original(address, count, slave)

        self.coordinator.safe_read = AsyncMock(side_effect=read)
        data = await self.poll()
        self.assertEqual(reads, 2)
        self.assertEqual(data["pv_total_power"], 2400)

    async def test_invalid_voltage_current_soc_soh_and_temperature(self):
        for address, offset, key, raw in (
            (30100, 19, "pv1_voltage", 65535),
            (30100, 20, "pv1_current", 65535),
            (30100, 31, "grid_voltage_r", 65535),
            (30100, 32, "ac_current_r", 65535),
            (30100, 40, "ac_frequency", 65535),
            (30100, 46, "inverter_temperature", 32767),
            (30100, 47, "heatsink_temperature", 32768),
            (30156, 8, "battery_voltage", 65535),
            (30156, 9, "battery_current", 32768),
            (30156, 26, "battery_soc", 101),
            (5123, 0, "bms_voltage", 65535),
            (5123, 3, "bms_temperature", 32767),
            (5123, 4, "bms_soc", 101),
            (5123, 5, "bms_cycles", 65535),
            (5123, 13, "bms_cell_voltage_max", 65535),
            (5123, 14, "bms_cell_voltage_min", 65535),
            (5123, 29, "bms_soh", 101),
            (30183, 0, "grid_current_r", 32767),
            (40901, 1, "charge_limit_soc", 101),
        ):
            with self.subTest(key=key):
                self.blocks = valid_blocks()
                self.blocks[address][offset] = raw
                self.assertIsNone((await self.poll()).get(key))

    async def test_invalid_sources_remove_only_their_derived_sensors(self):
        self.blocks[30100][19] = 65535
        self.blocks[30100][31] = 65535
        put_int(self.blocks[30183], 5, 700_000_000)
        data = await self.poll()
        self.assertIsNone(data.get("pv1_power"))
        # A missing phase value leaves no reliable split: no phase values.
        for key in ("ac_power_r", "load_power_r", "load_power_s", "load_power_t"):
            self.assertIsNone(data.get(key), key)
        self.assertEqual(data["pv2_power"], 1200)

    def single_phase(self, ac_total, volts, amps, grid_r):
        """Single-phase FH3X: S and T report 0 V and 0 A."""
        put_int(self.blocks[30100], 0, ac_total)
        self.blocks[30100][31:37] = [volts, amps, 0, 0, 0, 0]
        put_int(self.blocks[30183], 3, grid_r)

    def three_phase(self, ac_total, amps, grid=(0, 0, 0)):
        put_int(self.blocks[30100], 0, ac_total)
        self.blocks[30100][31:37] = [2300, amps[0], 2300, amps[1], 2300, amps[2]]
        for offset, value in zip((3, 5, 7), grid):
            put_int(self.blocks[30183], offset, value)

    async def test_phase_load_subtracts_inverter_power_when_charging_from_grid(self):
        # Seen live on 22 Nov 2026: H3X charging from the grid, AC total
        # -3458 W, grid L1 +3951 W. Load L1 was shown as 7.4 kW instead of
        # ~0.5 kW, because the unsigned AC current lost the direction.
        self.single_phase(-3458, 2300, 150, 3951)
        data = await self.poll()
        self.assertEqual(data["ac_power_r"], -3458)
        self.assertEqual(data["load_power_r"], 493)

    async def test_phase_load_adds_inverter_power_when_delivering(self):
        self.single_phase(3458, 2300, 150, -1000)
        data = await self.poll()
        self.assertEqual(data["ac_power_r"], 3458)
        self.assertEqual(data["load_power_r"], 2458)
        self.assertEqual(data["phase_power_method"], "calculated")

    async def test_single_phase_uses_active_power_not_voltage_times_current(self):
        # Seen live on 1 Dec 2026: P -43 W, Q 202 var, S 207 VA (the power
        # factor in the cloud portal showed 1.00). V x I gave about -207 W.
        self.single_phase(-43, 2290, 9, 300)
        data = await self.poll()
        self.assertEqual(data["ac_power_r"], -43)
        self.assertEqual(data["load_power_r"], 257)
        self.assertEqual(data["ac_power_s"], 0)
        self.assertEqual(data["ac_power_t"], 0)

    async def test_three_phase_symmetric_split(self):
        self.three_phase(2400, (43, 43, 43))
        data = await self.poll()
        self.assertEqual([data[f"ac_power_{p}"] for p in "rst"], [800, 800, 800])
        self.assertEqual(data["phase_power_method"], "estimated")

    async def test_three_phase_asymmetric_split_adds_up_to_the_total(self):
        # V x I: 1495 / 989 / 506 VA, active total 2400 W (power factor < 1)
        self.three_phase(2400, (65, 43, 22), grid=(100, -200, 50))
        data = await self.poll()
        split = [data[f"ac_power_{p}"] for p in "rst"]
        self.assertEqual(split, [1200, 794, 406])
        self.assertTrue(all(isinstance(x, int) for x in split))
        self.assertLessEqual(abs(sum(split) - 2400), 1)
        self.assertEqual(data["load_power_r"], 1300)
        self.assertEqual(data["load_power_s"], 594)

    async def test_three_phase_charging_split_is_negative(self):
        self.three_phase(-3000, (43, 43, 43))
        data = await self.poll()
        self.assertEqual([data[f"ac_power_{p}"] for p in "rst"], [-1000] * 3)

    async def test_pure_reactive_power_gives_no_active_phase_power(self):
        self.three_phase(0, (20, 20, 20))
        data = await self.poll()
        self.assertEqual([data[f"ac_power_{p}"] for p in "rst"], [0, 0, 0])

    async def test_no_current_but_active_power_is_not_published(self):
        self.three_phase(2000, (0, 0, 0))
        data = await self.poll()
        for key in ("ac_power_r", "load_power_r", "load_power_s", "phase_power_method"):
            self.assertIsNone(data.get(key), key)

    async def test_no_current_and_no_power_gives_zero(self):
        self.three_phase(0, (0, 0, 0))
        data = await self.poll()
        self.assertEqual([data[f"ac_power_{p}"] for p in "rst"], [0, 0, 0])

    async def test_more_active_power_than_currents_allow_is_not_published(self):
        # 3 x 989 VA cannot carry 5000 W active power
        self.three_phase(5000, (43, 43, 43))
        data = await self.poll()
        for key in ("ac_power_r", "load_power_r", "load_power_t"):
            self.assertIsNone(data.get(key), key)
        self.assertEqual(data["ac_total_power"], 5000)

    async def test_rounding_remainder_keeps_the_sum_exact(self):
        self.three_phase(1000, (43, 43, 43))
        data = await self.poll()
        split = [data[f"ac_power_{p}"] for p in "rst"]
        self.assertEqual(sum(split), 1000)
        self.assertEqual(sorted(split), [333, 333, 334])

    async def test_standby_power_without_current_reading_is_split_evenly(self):
        # Below 0.05 A the current registers read 0 while a few watts flow.
        # Within the tolerance this is published, split evenly, sum exact.
        self.three_phase(20, (0, 0, 0))
        data = await self.poll()
        split = [data[f"ac_power_{p}"] for p in "rst"]
        self.assertEqual(sum(split), 20)
        self.assertEqual(sorted(split), [6, 7, 7])

    def test_phase_count_from_model(self):
        count = validation_module.TelemetryValidator.phase_count_from_model
        self.assertEqual(count("FH3X5KHY1PEU"), 1)
        self.assertEqual(count("FH3X-10K-HY-3P"), 3)
        self.assertIsNone(count("FH3X-5K"))
        self.assertIsNone(count(None))

    async def test_three_phase_model_with_two_failed_phases_stays_estimated(self):
        await self.poll()
        self.coordinator.device_identity["model"] = "FH3X10KHY3PEU"
        put_int(self.blocks[30100], 0, 1000)
        self.blocks[30100][31:37] = [2300, 43, 0, 0, 0, 0]
        data = await self.poll()
        self.assertEqual(data["phase_power_method"], "estimated")
        self.assertEqual([data[f"ac_power_{p}"] for p in "rst"], [1000, 0, 0])

    async def test_single_phase_model_with_three_live_phases_is_not_published(self):
        await self.poll()
        self.coordinator.device_identity["model"] = "FH3X5KHY1PEU"
        self.three_phase(1000, (43, 43, 43))
        data = await self.poll()
        self.assertIsNone(data.get("load_power_r"))
        self.assertIsNone(data.get("phase_power_method"))

    async def test_single_phase_model_is_calculated(self):
        await self.poll()
        self.coordinator.device_identity["model"] = "FH3X5KHY1PEU"
        self.single_phase(-43, 2290, 9, 300)
        data = await self.poll()
        self.assertEqual(data["phase_power_method"], "calculated")
        self.assertEqual(data["load_power_r"], 257)

    async def test_small_excess_within_tolerance_is_accepted(self):
        # 0.1 A resolution: 3000 W on 3 x 989 VA is within the tolerance
        self.three_phase(3000, (43, 43, 43))
        data = await self.poll()
        self.assertEqual([data[f"ac_power_{p}"] for p in "rst"], [1000] * 3)

    async def test_phase_load_not_derived_without_valid_ac_total(self):
        put_int(self.blocks[30100], 0, 700_000_000)   # outside sanity range
        data = await self.poll()
        self.assertIsNone(data.get("ac_total_power"))
        for key in ("ac_power_r", "load_power_r", "load_power_s", "load_power_t"):
            self.assertIsNone(data.get(key), key)

    async def test_valid_charging_export_negative_temperatures_and_abrupt_changes(self):
        await self.poll()
        put_int(self.blocks[30156], 6, -15000)
        self.blocks[30156][9] = (-500) & 0xFFFF
        self.blocks[5123][3] = (-200) & 0xFFFF
        put_int(self.blocks[30100], 0, -22500)
        put_int(self.blocks[30100], 8, -100000)
        put_int(self.blocks[30183], 3, -50000)
        self.blocks[30183][0] = (-2000) & 0xFFFF
        data = await self.poll()
        self.assertEqual(data["battery_power"], -15000)
        self.assertEqual(data["battery_current"], -50)
        self.assertEqual(data["bms_temperature"], -20)
        self.assertEqual(data["ac_total_power"], -22500)
        self.assertEqual(data["load_power"], -122500)
        self.assertEqual(data["grid_power_r"], -50000)
        self.assertEqual(data["grid_current_r"], -200)

    async def test_zero_readings_and_full_soc_are_valid(self):
        self.blocks = {address: [0] * len(words) for address, words in self.blocks.items()}
        self.blocks[30156][26] = 100
        data = await self.poll()
        for key in ("battery_power", "battery_voltage", "battery_current", "pv_total_power",
                    "ac_frequency", "load_power", "bms_cell_voltage_min"):
            self.assertEqual(data[key], 0, key)
        self.assertEqual(data["battery_soc"], 100)

    async def test_rejected_sample_is_not_clamped_or_replaced_with_previous_value(self):
        self.assertEqual((await self.poll())["battery_power"], 1000)
        put_int(self.blocks[30156], 6, 700_000_000)
        self.assertIsNone((await self.poll()).get("battery_power"))
        put_int(self.blocks[30156], 6, 2000)
        self.assertEqual((await self.poll())["battery_power"], 2000)

    async def test_malformed_blocks_leave_other_blocks_working(self):
        for words in (None, [], [0] * 29, [0] * 31, [-1] * 30,
                      [65536] * 30, [True] * 30, [1.0] * 30, "x" * 30):
            with self.subTest(words=repr(words)[:40]):
                self.blocks[30156] = words
                data = await self.poll()
                self.assertIsNone(data.get("battery_power"))
                self.assertEqual(data["ac_total_power"], 3000)

    async def test_empty_or_error_responses_are_not_decoded(self):
        for response in (None, SimpleNamespace(isError=lambda: True),
                         SimpleNamespace(isError=lambda: False)):
            self.coordinator.client.read_holding_registers.side_effect = None
            self.coordinator.client.read_holding_registers.return_value = response
            self.assertIsNone(await self.coordinator.safe_read(30100, 48, 2))

    async def test_no_usable_blocks_fails_the_update(self):
        self.blocks = {address: [] for address in self.blocks}
        with self.assertRaises(UpdateFailed):
            await self.poll()

    async def test_transport_error_fails_the_update(self):
        self.coordinator.client.read_holding_registers.side_effect = coordinator_module.ModbusException("offline")
        with self.assertRaises(UpdateFailed):
            await self.poll()

    async def test_reversed_cell_voltage_extrema_are_rejected(self):
        self.blocks[5123][13:15] = [3200, 3300]
        data = await self.poll()
        self.assertIsNone(data.get("bms_cell_voltage_min"))
        self.assertIsNone(data.get("bms_cell_voltage_max"))
        self.assertEqual(data["bms_soc"], 50)

    async def test_nonfinite_negative_and_huge_energy_values_are_rejected(self):
        for address, offset, key in (
            (30100, 29, "pv_total_energy"), (30156, 0, "total_grid_import"),
            (30156, 2, "total_grid_export"), (30156, 18, "total_battery_charge"),
            (30156, 20, "total_battery_discharge"),
        ):
            for value in (float("nan"), float("inf"), float("-inf"), -1, 1e30):
                with self.subTest(key=key, value=value):
                    self.blocks = valid_blocks()
                    put_float(self.blocks[address], offset, value)
                    self.assertIsNone((await self.poll()).get(key))

    async def test_counters_require_confirmation_at_startup(self):
        first = await self.poll()
        for key in validation_module.COUNTER_RATES:
            self.assertIsNone(first.get(key), key)
        second = await self.poll()
        self.assertEqual(second["total_battery_charge"], 1000)
        self.assertEqual(second["bms_cycles"], 100)

    async def test_single_startup_counter_spike_is_never_published(self):
        put_float(self.blocks[30156], 18, 900_000)
        self.assertIsNone((await self.poll()).get("total_battery_charge"))
        put_float(self.blocks[30156], 18, 1000)
        self.assertIsNone((await self.poll()).get("total_battery_charge"))
        self.assertEqual((await self.poll())["total_battery_charge"], 1000)

    async def test_counter_spike_never_poisons_baseline_even_when_repeated(self):
        await self.poll()
        await self.poll()
        put_float(self.blocks[30156], 18, 5000)
        for _ in range(3):
            self.assertIsNone((await self.poll()).get("total_battery_charge"))
        put_float(self.blocks[30156], 18, 1000.1)
        self.assertAlmostEqual((await self.poll())["total_battery_charge"], 1000.1, places=3)

    async def test_counter_dip_is_skipped_and_real_reset_is_confirmed(self):
        await self.poll()
        await self.poll()
        put_float(self.blocks[30156], 18, 0)
        self.assertIsNone((await self.poll()).get("total_battery_charge"))
        put_float(self.blocks[30156], 18, 1000)
        self.assertEqual((await self.poll())["total_battery_charge"], 1000)
        put_float(self.blocks[30156], 18, 0)
        self.assertIsNone((await self.poll()).get("total_battery_charge"))
        self.assertEqual((await self.poll())["total_battery_charge"], 0)

    async def test_counter_drifting_down_stays_known_at_its_last_value(self):
        # Seen live: EPS output energy drifted down by 10 Wh in 16 h while the
        # EPS output was not used; the sensor was unknown all that time.
        put_float(self.blocks[30156], 24, 159.2734375)
        await self.poll()
        first = (await self.poll())["eps_output_energy"]
        for value in (159.273330688477, 159.27, 159.263412475586):
            put_float(self.blocks[30156], 24, value)
            self.assertAlmostEqual((await self.poll())["eps_output_energy"], first, places=6)
        put_float(self.blocks[30156], 24, 159.3)      # rises again: shown
        self.assertAlmostEqual((await self.poll())["eps_output_energy"], 159.3, places=3)

    async def test_counter_drifting_down_is_confirmed_at_startup(self):
        # Seen live after a restart: every sample a bit lower than the one
        # before, so the startup value was never confirmed (unknown 11 min).
        values = (159.263412475586, 159.2633, 159.26329, 159.2632)
        put_float(self.blocks[30156], 24, values[0])
        self.assertIsNone((await self.poll()).get("eps_output_energy"))
        for value in values[1:]:
            put_float(self.blocks[30156], 24, value)
            self.assertAlmostEqual(
                (await self.poll())["eps_output_energy"], values[0], places=4)

    async def test_counter_gap_uses_elapsed_time_since_last_valid_value(self):
        await self.poll()
        await self.poll()
        self.now += 3600
        put_float(self.blocks[30156], 18, 1020)
        self.assertEqual((await self.poll())["total_battery_charge"], 1020)

    async def test_missing_or_invalid_sample_breaks_counter_confirmation(self):
        await self.poll()
        put_float(self.blocks[30156], 18, float("nan"))
        await self.poll()
        put_float(self.blocks[30156], 18, 1000)
        self.assertIsNone((await self.poll()).get("total_battery_charge"))
        self.assertEqual((await self.poll())["total_battery_charge"], 1000)

    async def test_large_valid_float32_counter_keeps_working_at_its_precision(self):
        put_float(self.blocks[30156], 18, 2_000_000)
        await self.poll()
        await self.poll()
        put_float(self.blocks[30156], 18, 2_000_000.125)
        self.assertEqual((await self.poll())["total_battery_charge"], 2_000_000.125)

    async def test_repeated_bad_value_logs_once_until_recovery(self):
        put_int(self.blocks[30156], 6, 700_000_000)
        await self.poll()
        await self.poll()
        self.assertEqual(validation_module._LOGGER.warning.call_count, 1)
        put_int(self.blocks[30156], 6, 1000)
        await self.poll()
        put_int(self.blocks[30156], 6, 700_000_000)
        await self.poll()
        self.assertEqual(validation_module._LOGGER.warning.call_count, 2)

    async def test_exact_negative_energy_values_from_reported_logs(self):
        for address, offset, key, value in (
            (30156, 0, "total_grid_import", -1.46215599273087e37),
            (30100, 29, "pv_total_energy", -4.92869640932547e-31),
            (30156, 18, "total_battery_charge", -5.1825399857844e-17),
        ):
            with self.subTest(key=key):
                put_float(self.blocks[address], offset, value)
                self.assertIsNone((await self.poll()).get(key))

    async def test_reported_small_counter_decrease_is_never_treated_as_reset(self):
        put_float(self.blocks[30156], 0, 2025.52001953125)
        await self.poll()
        await self.poll()
        for value in (2025.50854492188, 2025.50854492188, 2025.515):
            put_float(self.blocks[30156], 0, value)
            # small dip: the last accepted value stays, the sensor stays known
            self.assertAlmostEqual(
                (await self.poll())["total_grid_import"], 2025.52001953125, places=6)
        put_float(self.blocks[30156], 0, 2025.53)
        self.assertAlmostEqual((await self.poll())["total_grid_import"], 2025.53, places=3)


if __name__ == "__main__":
    unittest.main()
