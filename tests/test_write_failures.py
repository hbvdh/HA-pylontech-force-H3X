"""An unconfirmed write must raise, so UI and automations see the failure."""
import asyncio
from dataclasses import dataclass
import importlib
from pathlib import Path
import sys
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch


@dataclass
class DescriptionStub:
    key: str = ""
    name: str | None = None
    icon: str | None = None
    options: list | None = None
    native_unit_of_measurement: str | None = None
    device_class: str | None = None
    native_min_value: float | None = None
    native_max_value: float | None = None
    native_step: float | None = None
    mode: str | None = None
    entity_category: str | None = None
    entity_registry_enabled_default: bool = True


class DeviceInfoStub(dict):
    """Stands in for Home Assistant's DeviceInfo (a dict on older versions)."""



class CoordinatorEntityStub:
    def __init__(self, coordinator):
        self.coordinator = coordinator

    def _handle_coordinator_update(self):
        pass


class HomeAssistantErrorStub(Exception):
    pass


def load_platform(name):
    package = f"fh3x_write_test_{name}"
    modules = {mod: ModuleType(mod) for mod in (
        "homeassistant", "homeassistant.components",
        f"homeassistant.components.{name}", "homeassistant.config_entries",
        "homeassistant.const", "homeassistant.core", "homeassistant.exceptions",
        "homeassistant.helpers", "homeassistant.helpers.entity_platform",
        "homeassistant.helpers.device_registry", "homeassistant.helpers.update_coordinator", package,
    )}
    component = modules[f"homeassistant.components.{name}"]
    component.NumberEntity = component.SwitchEntity = component.SelectEntity = object
    component.TimeEntity = object
    component.TimeEntityDescription = DescriptionStub
    component.NumberEntityDescription = DescriptionStub
    component.SwitchEntityDescription = DescriptionStub
    component.SelectEntityDescription = DescriptionStub
    component.NumberMode = SimpleNamespace(BOX="box", SLIDER="slider")
    modules["homeassistant.config_entries"].ConfigEntry = object
    modules["homeassistant.const"].PERCENTAGE = "%"
    modules["homeassistant.const"].EntityCategory = SimpleNamespace(CONFIG="config")
    modules["homeassistant.core"].HomeAssistant = object
    modules["homeassistant.core"].callback = lambda func: func
    modules["homeassistant.exceptions"].HomeAssistantError = HomeAssistantErrorStub
    modules["homeassistant.helpers.entity_platform"].AddEntitiesCallback = object
    modules["homeassistant.helpers.update_coordinator"].CoordinatorEntity = CoordinatorEntityStub
    modules["homeassistant.helpers.device_registry"].DeviceInfo = DeviceInfoStub
    modules[package].__path__ = [str(
        Path(__file__).resolve().parents[1] / "custom_components" / "pylon_fh3x"
    )]
    with patch.dict(sys.modules, modules):
        return importlib.import_module(f"{package}.{name}")


def make_entity(cls, description, data, success, refused=None):
    coordinator = SimpleNamespace(
        data=dict(data),
        # The coordinator replaces the text when the write was never sent.
        write_failure_message=lambda default: refused or default,
        async_write_register=AsyncMock(return_value=success),
        async_write_register_32bit=AsyncMock(return_value=success),
    )
    entry = SimpleNamespace(data={"host": "test"}, entry_id="test", title="Test")
    entity = cls(coordinator, description, entry)
    entity.state_writes = 0

    def write_state():
        entity.state_writes += 1

    entity.async_write_ha_state = write_state
    return entity


class NumberWriteTests(unittest.TestCase):
    def setUp(self):
        self.platform = load_platform("number")
        self.descriptions = {d.key: d for d in self.platform.NUMBER_TYPES}

    def _entity(self, key, data, success):
        return make_entity(
            self.platform.PylontechNumber, self.descriptions[key], data, success
        )

    def test_failed_write_raises_and_keeps_state(self):
        entity = self._entity("charge_limit_soc", {"charge_limit_soc": 90}, False)
        with self.assertRaises(HomeAssistantErrorStub):
            asyncio.run(entity.async_set_native_value(80))
        self.assertEqual(entity.coordinator.data["charge_limit_soc"], 90)
        self.assertEqual(entity.state_writes, 0)

    def test_error_says_not_confirmed_or_never_sent(self):
        entity = self._entity("charge_limit_soc", {"charge_limit_soc": 90}, False)
        with self.assertRaises(HomeAssistantErrorStub) as raised:
            asyncio.run(entity.async_set_native_value(80))
        self.assertIn("did not confirm", str(raised.exception))

        entity = make_entity(
            self.platform.PylontechNumber, self.descriptions["charge_limit_soc"],
            {"charge_limit_soc": 90}, False, refused="Not sent: serial number check",
        )
        with self.assertRaises(HomeAssistantErrorStub) as raised:
            asyncio.run(entity.async_set_native_value(80))
        self.assertEqual(str(raised.exception), "Not sent: serial number check")

    def test_failed_32bit_write_raises_and_keeps_state(self):
        entity = self._entity(
            "meter_export_power_max", {"meter_export_power_max": -5000}, False
        )
        with self.assertRaises(HomeAssistantErrorStub):
            asyncio.run(entity.async_set_native_value(-3000))
        self.assertEqual(entity.coordinator.data["meter_export_power_max"], -5000)

    def test_confirmed_write_leaves_publishing_to_the_coordinator(self):
        entity = self._entity("charge_discharge_power", {"charge_discharge_power": 0}, True)
        asyncio.run(entity.async_set_native_value(-50))
        entity.coordinator.async_write_register.assert_awaited_once_with(
            address=40901, value=-500, slave=2
        )
        # That the new value is shown is tested in tests_ha.
        self.assertEqual(entity.coordinator.data, {"charge_discharge_power": 0})


class SwitchWriteTests(unittest.TestCase):
    def setUp(self):
        self.platform = load_platform("switch")
        self.description = next(
            d for d in self.platform.SWITCH_TYPES if d.key == "heat_pump"
        )

    def _entity(self, data, success):
        return make_entity(
            self.platform.PylontechSwitch, self.description, data, success
        )

    def test_failed_turn_on_raises_and_keeps_state(self):
        entity = self._entity({"heat_pump": 0}, False)
        with self.assertRaises(HomeAssistantErrorStub):
            asyncio.run(entity.async_turn_on())
        self.assertEqual(entity.coordinator.data["heat_pump"], 0)
        self.assertEqual(entity.state_writes, 0)

    def test_failed_turn_off_raises_and_keeps_state(self):
        entity = self._entity({"heat_pump": 1}, False)
        with self.assertRaises(HomeAssistantErrorStub):
            asyncio.run(entity.async_turn_off())
        self.assertEqual(entity.coordinator.data["heat_pump"], 1)

    def test_confirmed_turn_on_and_off_leave_publishing_to_the_coordinator(self):
        entity = self._entity({"heat_pump": 0}, True)
        for action, value in ((entity.async_turn_on, 1), (entity.async_turn_off, 0)):
            asyncio.run(action())
            entity.coordinator.async_write_register.assert_awaited_with(
                address=40848, value=value, slave=2)
            self.assertEqual(entity.coordinator.data, {"heat_pump": 0})


class SelectWriteTests(unittest.TestCase):
    def setUp(self):
        self.platform = load_platform("select")

    def test_failed_mode_write_raises_and_keeps_state(self):
        entity = make_entity(
            self.platform.PylontechSelect, self.platform.SELECT_TYPES[0],
            {"ems_mode": "0"}, False,
        )
        with self.assertRaises(HomeAssistantErrorStub):
            asyncio.run(entity.async_select_option("User mode"))
        self.assertEqual(entity.coordinator.data["ems_mode"], "0")
        self.assertEqual(entity.state_writes, 0)


if __name__ == "__main__":
    unittest.main()
