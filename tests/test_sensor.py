"""Import the actual sensor platform with strict Home Assistant API stubs."""
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import patch

class DeviceInfoStub(dict):
    """Stands in for Home Assistant's DeviceInfo (a dict on older versions)."""



class SensorEntityStub:
    pass


class RestoreSensorStub(SensorEntityStub):
    """Stands in for RestoreSensor: returns what the test put in last_data."""

    last_data = None

    async def async_added_to_hass(self):
        pass

    async def async_get_last_sensor_data(self):
        return self.last_data


class CoordinatorEntityStub:
    def __init__(self, coordinator):
        self.coordinator = coordinator

    async def async_added_to_hass(self):
        await super().async_added_to_hass() if hasattr(super(), "async_added_to_hass") else None


def load_sensor():
    """Keep power and apparent-power constants separate, as Home Assistant does.

    Reference: home-assistant/core, homeassistant/const.py (2026.9.0).
    Stubs deliberately do not invent constants via __getattr__.
    """
    modules = {name: ModuleType(name) for name in (
        "homeassistant", "homeassistant.components", "homeassistant.components.sensor",
        "homeassistant.config_entries", "homeassistant.const", "homeassistant.core",
        "homeassistant.helpers", "homeassistant.helpers.entity_platform",
        "homeassistant.helpers.device_registry", "homeassistant.helpers.update_coordinator", "fh3x_sensor_test",
    )}
    sensor = modules["homeassistant.components.sensor"]
    sensor.SensorDeviceClass = SimpleNamespace(**{name: name.lower() for name in (
        "VOLTAGE", "CURRENT", "POWER", "APPARENT_POWER", "ENERGY", "FREQUENCY",
        "BATTERY", "TEMPERATURE", "ENERGY_STORAGE",
    )})
    sensor.SensorStateClass = SimpleNamespace(MEASUREMENT="measurement", TOTAL="total", TOTAL_INCREASING="total_increasing")
    sensor.SensorEntity = SensorEntityStub
    sensor.RestoreSensor = RestoreSensorStub
    sensor.SensorEntityDescription = SimpleNamespace
    constants = modules["homeassistant.const"]
    constants.PERCENTAGE = "%"
    constants.EntityCategory = SimpleNamespace(DIAGNOSTIC="diagnostic", CONFIG="config")
    for name, values in {
        "UnitOfPower": {"WATT": "W", "KILO_WATT": "kW"},
        "UnitOfApparentPower": {"VOLT_AMPERE": "VA"},
        "UnitOfElectricCurrent": {"AMPERE": "A", "MILLIAMPERE": "mA"},
        "UnitOfElectricPotential": {"VOLT": "V"},
        "UnitOfEnergy": {"KILO_WATT_HOUR": "kWh"},
        "UnitOfFrequency": {"HERTZ": "Hz"},
        "UnitOfTemperature": {"CELSIUS": "°C"},
        "UnitOfTime": {"SECONDS": "s"},
    }.items():
        setattr(constants, name, SimpleNamespace(**values))
    modules["homeassistant.config_entries"].ConfigEntry = object
    modules["homeassistant.core"].HomeAssistant = object
    modules["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object
    modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = CoordinatorEntityStub
    modules["homeassistant.helpers.device_registry"].DeviceInfo = DeviceInfoStub
    modules["fh3x_sensor_test"].__path__ = [str(
        Path(__file__).resolve().parents[1] / "custom_components" / "pylon_fh3x"
    )]
    with patch.dict(sys.modules, modules):
        return importlib.import_module("fh3x_sensor_test.sensor")


class SensorTests(unittest.TestCase):
    def test_platform_imports_and_uses_valid_power_units(self):
        platform = load_sensor()
        for description in platform.SENSOR_TYPES:
            with self.subTest(key=description.key):
                device_class = getattr(description, "device_class", None)
                if device_class == "apparent_power":
                    self.assertEqual(description.native_unit_of_measurement, "VA")
                elif device_class == "power":
                    self.assertEqual(description.native_unit_of_measurement, "W")

    def test_phase_grid_and_load_power_are_active_power_in_watt(self):
        # 30186-30190 are active power (W); load per phase is derived from them.
        platform = load_sensor()
        desc = {d.key: d for d in platform.SENSOR_TYPES}
        for key in ("grid_power_r", "grid_power_s", "grid_power_t",
                    "load_power_r", "load_power_s", "load_power_t"):
            with self.subTest(key=key):
                self.assertEqual(desc[key].device_class, "power")
                self.assertEqual(desc[key].native_unit_of_measurement, "W")
                self.assertEqual(desc[key].state_class, "measurement")
        # nothing in the integration is apparent power any more
        self.assertFalse([d.key for d in platform.SENSOR_TYPES
                          if getattr(d, "device_class", None) == "apparent_power"])

    def test_rejected_value_is_unknown_and_recovers_in_sensor(self):
        platform = load_sensor()
        description = next(item for item in platform.SENSOR_TYPES if item.key == "total_grid_import")
        coordinator = SimpleNamespace(data={"total_grid_import": 2025.52})
        entry = SimpleNamespace(data={"host": "test"}, entry_id="test", title="Test")
        sensor = platform.PylontechSensor(coordinator, description, entry)
        self.assertEqual(sensor.native_value, 2025.52)
        coordinator.data = {}
        self.assertIsNone(sensor.native_value)
        coordinator.data = {"total_grid_import": 2025.53}
        self.assertEqual(sensor.native_value, 2025.53)

    def test_firmware_update_state_is_text_with_raw_code(self):
        platform = load_sensor()
        coordinator = SimpleNamespace(data={"firmware_update_state": 2})
        entry = SimpleNamespace(data={"host": "test"}, entry_id="test", title="Test")
        sensor = platform.PylontechFirmwareStateSensor(
            coordinator, platform.FIRMWARE_UPDATE_STATE_SENSOR, entry
        )
        self.assertEqual(sensor.native_value, "Update finished")
        self.assertEqual(sensor.extra_state_attributes, {"code": 2})
        coordinator.data = {"firmware_update_state": 0}
        self.assertEqual(sensor.native_value, "Idle")
        coordinator.data = {"firmware_update_state": 7}
        self.assertEqual(sensor.native_value, "Unknown (7)")
        coordinator.data = {}
        self.assertIsNone(sensor.native_value)

    def test_total_counter_never_shows_a_small_dip(self):
        import asyncio

        platform = load_sensor()
        entry = SimpleNamespace(data={"host": "test"}, entry_id="test", title="Test")
        desc = {d.key: d for d in platform.SENSOR_TYPES}["eps_output_energy"]
        coordinator = SimpleNamespace(data={})
        sensor = platform.PylontechTotalSensor(coordinator, desc, entry)
        # Value recorded before the restart, restored at startup
        sensor.last_data = SimpleNamespace(native_value=159.273345947266)
        asyncio.run(sensor.async_added_to_hass())
        # Seen live: one float32 step lower right after the restart
        coordinator.data = {"eps_output_energy": 159.273330688477}
        self.assertEqual(sensor.native_value, 159.273345947266)
        coordinator.data = {"eps_output_energy": 159.263412475586}  # 10 Wh lower
        self.assertEqual(sensor.native_value, 159.273345947266)
        coordinator.data = {"eps_output_energy": 159.29}
        self.assertEqual(sensor.native_value, 159.29)
        coordinator.data = {"eps_output_energy": 159.2895}      # dip again
        self.assertEqual(sensor.native_value, 159.29)
        # a real reset (daily counter at midnight) passes through
        coordinator.data = {"eps_output_energy": 0.0}
        self.assertEqual(sensor.native_value, 0.0)
        coordinator.data = {"eps_output_energy": 0.01}
        self.assertEqual(sensor.native_value, 0.01)
        coordinator.data = {}
        self.assertIsNone(sensor.native_value)

    def test_small_dip_is_held_and_reset_passes(self):
        platform = load_sensor()
        self.assertTrue(platform.small_dip(159.273330688477, 159.263412475586))  # live
        self.assertTrue(platform.small_dip(1300.19, 1299.0))
        self.assertFalse(platform.small_dip(0.05, 0.0))         # daily reset from 50 Wh
        self.assertFalse(platform.small_dip(1300.19, 100.0))    # real reset
        self.assertFalse(platform.small_dip(10.0, 10.5))        # rising
        self.assertFalse(platform.small_dip(None, 5.0))

    def test_total_increasing_sensors_use_the_total_class(self):
        import asyncio

        platform = load_sensor()
        entry = SimpleNamespace(data={"host": "test"}, entry_id="e1", title="Test")
        coordinator = SimpleNamespace(
            data={}, bms_system_enabled=True,
            bms_cell_voltages_enabled=False, bms_cell_temperatures_enabled=False,
        )
        hass = SimpleNamespace(data={platform.DOMAIN: {"e1": coordinator}})
        added = []
        asyncio.run(platform.async_setup_entry(hass, entry, added.extend))
        totals = [e for e in added
                  if getattr(e.entity_description, "state_class", None) == "total_increasing"]
        self.assertTrue(totals)
        for entity in totals:
            self.assertIsInstance(entity, platform.PylontechTotalSensor,
                                  entity.entity_description.key)

    def test_grid_profile_sensor(self):
        platform = load_sensor()
        entry = SimpleNamespace(data={"host": "test"}, entry_id="test", title="Test")
        coordinator = SimpleNamespace(
            data={"grid_profile_overvoltage_1_v": 253.0, "battery_soc": 50,
                  "grid_profile_overfrequency_response": "on"},
            device_identity={"pcs_safety_type": 5},
        )
        sensor = platform.PylontechGridProfileSensor(
            coordinator, platform.GRID_PROFILE_SENSOR, entry
        )
        self.assertEqual(sensor.native_value, "NL EN 50549-1:2019")
        self.assertEqual(sensor.extra_state_attributes, {
            "overvoltage_1_v": 253.0, "overfrequency_response": "on",
            "standard_number": 5,
        })
        coordinator.device_identity = {"pcs_safety_type": 9}
        self.assertEqual(sensor.native_value, "standard 9")
        coordinator.device_identity, coordinator.data = {}, {}
        self.assertIsNone(sensor.native_value)
        self.assertFalse(sensor.available)

    def test_exception_codes_sensor(self):
        platform = load_sensor()
        entry = SimpleNamespace(data={"host": "test"}, entry_id="test", title="Test")
        coordinator = SimpleNamespace(data={"exception_codes": [40, 108] * 5})
        sensor = platform.PylontechExceptionCodesSensor(
            coordinator, platform.EXCEPTION_CODES_SENSOR, entry
        )
        self.assertEqual(sensor.native_value, "40, 108")
        attributes = sensor.extra_state_attributes
        self.assertEqual(attributes["codes"], [40, 108] * 5)
        self.assertEqual(attributes["names"][:2], ["shutdown", "code 108"])
        coordinator.data = {"exception_codes": [0] * 10}
        self.assertEqual(sensor.native_value, "none")
        self.assertEqual(sensor.extra_state_attributes["names"], [None] * 10)
        coordinator.data = {}
        self.assertIsNone(sensor.native_value)
        self.assertFalse(sensor.available)

    def test_ac_coupled_sensors_only_when_block_is_read(self):
        import asyncio

        platform = load_sensor()
        entry = SimpleNamespace(data={"host": "test"}, entry_id="e1", title="Test")
        for enabled in (False, True):
            coordinator = SimpleNamespace(
                data={}, ac_coupled_pv_enabled=enabled, eps_current_enabled=enabled,
                bms_system_enabled=enabled,
            )
            hass = SimpleNamespace(data={platform.DOMAIN: {"e1": coordinator}})
            added = []
            asyncio.run(platform.async_setup_entry(hass, entry, added.extend))
            keys = {entity.entity_description.key for entity in added}
            with self.subTest(enabled=enabled):
                self.assertEqual("acc_power_total" in keys, enabled)
                self.assertEqual("eps_current_r" in keys, enabled)
                self.assertEqual("bms_cell_voltage_delta" in keys, enabled)
                self.assertIn("third_party_meter_power", keys)
                self.assertIn("firmware_update_state", keys)

    def test_cell_sensors_follow_their_blocks(self):
        import asyncio

        platform = load_sensor()
        entry = SimpleNamespace(data={"host": "test"}, entry_id="e1", title="Test")
        for volts, temps in ((False, False), (True, False), (True, True)):
            coordinator = SimpleNamespace(
                data={}, bms_system_enabled=True,
                bms_cell_voltages_enabled=volts, bms_cell_temperatures_enabled=temps,
            )
            hass = SimpleNamespace(data={platform.DOMAIN: {"e1": coordinator}})
            added = []
            asyncio.run(platform.async_setup_entry(hass, entry, added.extend))
            keys = {entity.entity_description.key for entity in added}
            with self.subTest(volts=volts, temps=temps):
                self.assertEqual("bms_cell_voltage_avg" in keys, volts)
                self.assertEqual("bms_cell_temperature_avg" in keys, temps)

    def test_cell_voltage_sensor_attributes(self):
        platform = load_sensor()
        cells = [3.265] * 96
        cells[11], cells[36] = 3.258, 3.271
        coordinator = SimpleNamespace(
            data={"bms_cell_voltage_avg": 3.2650, "bms_cell_voltages": cells}
        )
        entry = SimpleNamespace(data={"host": "test"}, entry_id="test", title="Test")
        sensor = platform.PylontechCellSensor(
            coordinator, platform.BMS_CELL_VOLTAGES_SENSOR, entry,
            cells_key="bms_cell_voltages", spread_scale=1000,
        )
        self.assertEqual(sensor.native_value, 3.265)
        attrs = sensor.extra_state_attributes
        self.assertEqual(attrs["min"], 3.258)
        self.assertEqual(attrs["min_cell"], 12)
        self.assertEqual(attrs["max_cell"], 37)
        self.assertEqual(attrs["spread"], 13.0)
        self.assertEqual(len(attrs["cells"]), 96)
        # the 96-value list is never written to the recorder
        self.assertIn("cells", platform.PylontechCellSensor._unrecorded_attributes)
        self.assertNotIn("min", platform.PylontechCellSensor._unrecorded_attributes)
        coordinator.data = {}
        self.assertIsNone(sensor.native_value)
        self.assertEqual(sensor.extra_state_attributes, {})

    def test_grid_mode_is_text_with_raw_code(self):
        platform = load_sensor()
        coordinator = SimpleNamespace(data={"grid_mode": 1})
        entry = SimpleNamespace(data={"host": "test"}, entry_id="test", title="Test")
        sensor = platform.PylontechGridModeSensor(coordinator, platform.GRID_MODE_SENSOR, entry)
        self.assertEqual(sensor.native_value, "Grid-tied")
        self.assertEqual(sensor.extra_state_attributes, {"code": 1})
        coordinator.data = {"grid_mode": 2}
        self.assertEqual(sensor.native_value, "Backup")
        coordinator.data = {}
        self.assertIsNone(sensor.native_value)

    def test_group1_sensors_and_their_defaults(self):
        import asyncio

        platform = load_sensor()
        entry = SimpleNamespace(data={"host": "test"}, entry_id="e1", title="Test")

        def setup(bms_system):
            coordinator = SimpleNamespace(
                data={}, bms_system_enabled=bms_system,
                bms_cell_voltages_enabled=False, bms_cell_temperatures_enabled=False,
            )
            hass = SimpleNamespace(data={platform.DOMAIN: {"e1": coordinator}})
            added = []
            asyncio.run(platform.async_setup_entry(hass, entry, added.extend))
            # HA's default for entity_registry_enabled_default is True.
            return {e.entity_description.key: getattr(
                e.entity_description, "entity_registry_enabled_default", True)
                for e in added} | {"_desc": {e.entity_description.key: e.entity_description for e in added}}

        on = setup(True)
        # always there (normal poll): grid mode visible, isolation diagnostic
        self.assertIn("grid_mode", on)
        self.assertFalse(on["isolation_resistance"])
        # health values from the normal poll: diagnostic, off by default
        for key in ("dc_injection_current", "leakage_current", "n_pe_voltage",
                    "dc_bus_voltage"):
            self.assertFalse(on[key], key)
            self.assertEqual(on["_desc"][key].entity_category, "diagnostic")
        # grid profile, exception codes, clock drift: diagnostic, off by default
        for key in ("grid_profile", "exception_codes", "clock_drift"):
            self.assertFalse(on[key], key)
            self.assertEqual(on["_desc"][key].entity_category, "diagnostic")
        # with extended battery statistics: visible ...
        for key in ("bms_charge_energy_today", "bms_discharge_energy_today",
                    "bms_terminal_temperature_max"):
            self.assertTrue(on[key], key)
        # ... and diagnostic, off by default
        for key in ("bms_terminal_temperature_min", "bms_terminal_temperature_max_channel",
                    "bms_terminal_temperature_min_channel", "bms_insulation_resistance",
                    "bms_insulation_error_level"):
            self.assertFalse(on[key], key)
        self.assertEqual(on["_desc"]["bms_charge_energy_today"].state_class, "total_increasing")

        off = setup(False)
        self.assertIn("grid_mode", off)
        self.assertIn("isolation_resistance", off)
        self.assertNotIn("bms_charge_energy_today", off)
        self.assertNotIn("bms_terminal_temperature_max", off)

    def test_energy_per_day_and_month_on_by_default(self):
        platform = load_sensor()
        since = object()
        coordinator = SimpleNamespace(
            data={"grid_import_today": 16.0},
            period_energy=SimpleNamespace(since=lambda counter, period: (since, counter, period)),
        )
        added = []
        import asyncio
        hass = SimpleNamespace(data={"pylon_fh3x": {"e": coordinator}})
        entry = SimpleNamespace(data={"host": "h"}, entry_id="e", title="T")
        with patch.object(platform, "device_info", lambda *args: {}):
            asyncio.run(platform.async_setup_entry(hass, entry, added.extend))
        sensors = {
            e.entity_description.key: e for e in added
            if isinstance(e, platform.PylontechPeriodEnergySensor)
        }
        self.assertEqual(len(sensors), 12)
        self.assertFalse(any(
            hasattr(e.entity_description, "entity_registry_enabled_default")
            for e in sensors.values()
        ))
        today = sensors["grid_import_today"]
        self.assertEqual(today.entity_description.name, "Grid Import Today")
        self.assertEqual(today.native_value, 16.0)
        self.assertEqual(today.last_reset, (since, "total_grid_import", "today"))
        self.assertIsNone(sensors["battery_charge_this_month"].native_value)
