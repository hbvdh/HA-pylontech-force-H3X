"""Diagnostics download: content, redaction and the recent-warnings buffer."""
import asyncio
from datetime import timedelta
import importlib
import json
import logging
from pathlib import Path
import sys
import time
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

PACKAGE = "fh3x_diagnostics_test"
HOST = "192.168.1.50"
SERIAL = "PNABC1234567890"
OTHER_SERIAL = "PNXYZ0987654321"


class CoordinatorStub:
    def __init__(self, *args, **kwargs):
        self.data = {}


def load():
    names = (
        "pymodbus", "pymodbus.client", "pymodbus.exceptions",
        "homeassistant", "homeassistant.config_entries", "homeassistant.core",
        "homeassistant.loader", "homeassistant.helpers",
        "homeassistant.helpers.update_coordinator", PACKAGE,
    )
    modules = {name: ModuleType(name) for name in names}
    modules["pymodbus.client"].AsyncModbusTcpClient = lambda **kwargs: SimpleNamespace()
    modules["pymodbus.exceptions"].ModbusException = type("ModbusException", (Exception,), {})
    modules["homeassistant.config_entries"].ConfigEntry = object
    modules["homeassistant.core"].HomeAssistant = object
    modules["homeassistant.loader"].async_get_integration = AsyncMock(
        return_value=SimpleNamespace(version="9.9.9")
    )
    framework = modules["homeassistant.helpers.update_coordinator"]
    framework.DataUpdateCoordinator = CoordinatorStub
    framework.UpdateFailed = type("UpdateFailed", (Exception,), {})
    modules[PACKAGE].__path__ = [str(
        Path(__file__).resolve().parents[1] / "custom_components" / "pylon_fh3x"
    )]
    with patch.dict(sys.modules, modules):
        return (
            importlib.import_module(f"{PACKAGE}.diagnostics"),
            importlib.import_module(f"{PACKAGE}.coordinator"),
        )


diagnostics, coordinator_module = load()


class RecentWarningsTests(unittest.TestCase):
    def setUp(self):
        self.buffer = coordinator_module.RecentWarnings(maxlen=3)
        self.logger = logging.getLogger(f"{PACKAGE}.test_parent")
        self.logger.propagate = False
        self.logger.addHandler(self.buffer)
        self.addCleanup(self.logger.removeHandler, self.buffer)

    def _child(self, name):
        logger = logging.getLogger(f"{PACKAGE}.test_parent.{name}")
        logger.setLevel(logging.DEBUG)
        return logger

    def test_validation_and_other_warnings_are_kept_apart(self):
        self._child("validation").warning("Ignoring Pylontech value %s=%r", "pv1_voltage", 9999)
        self._child("coordinator").warning("Modbus read failed at %s", 30100)
        self.assertEqual(
            [entry["message"] for entry in self.buffer.rejected_values],
            ["Ignoring Pylontech value pv1_voltage=9999"],
        )
        self.assertEqual(
            [entry["message"] for entry in self.buffer.other],
            ["Modbus read failed at 30100"],
        )
        self.assertEqual(self.buffer.other[0]["source"], "coordinator")

    def test_only_the_last_entries_are_kept(self):
        for n in range(5):
            self._child("coordinator").warning("warning %s", n)
        self.assertEqual(
            [entry["message"] for entry in self.buffer.other],
            ["warning 2", "warning 3", "warning 4"],
        )

    def test_info_and_debug_are_ignored(self):
        self._child("coordinator").info("serial number learned")
        self._child("coordinator").debug("read 30100 ok")
        self.assertEqual(list(self.buffer.other), [])

    def test_a_broken_log_call_is_dropped_silently(self):
        self._child("coordinator").warning("%s %s", "only one argument")
        self.assertEqual(list(self.buffer.other), [])


class DiagnosticsTests(unittest.TestCase):
    def _setup(self, loaded=True):
        guard = coordinator_module.IdentityGuard(SERIAL)
        warnings = coordinator_module.RecentWarnings()
        warnings.other.append({
            "time": "2026-12-29T12:00:00+01:00", "level": "WARNING",
            "source": "coordinator",
            "message": f"The configured H3X answers again at {HOST}; resuming.",
        })
        warnings.rejected_values.append({
            "time": "2026-12-29T12:00:05+01:00", "level": "WARNING",
            "source": "validation",
            "message": "Ignoring Pylontech value pv1_voltage=9999",
        })
        coordinator = SimpleNamespace(
            host=HOST,
            data={"bms_soc": 85, "serial": SERIAL, "pv1_voltage": 412.3},
            device_identity={"model": "FH3X5KHY1PEU", "serial": SERIAL,
                             "pcs_version": "V1.0.0.43"},
            identity_guard=guard,
            recent_warnings=warnings,
            update_interval=timedelta(seconds=5),
            last_update_success=True,
            _bad_polls=0,
            use_single_block_read=False,
            _optional_failures={30600: 0, 0x1500: 0, 40937: 1},
            _optional_paused={0x1500},
            _optional_disabled={40932},
            _optional_next_read={30600: time.monotonic() + 120, 0x1500: time.monotonic() + 3000},
            battery_details=True,
            _bms_module_count=4,
            _bms_cell_count=128,
        )
        entry = SimpleNamespace(
            entry_id="e1", title="Pylontech Force H3X",
            data={"host": HOST, "port": 502, "serial": SERIAL, "unique_id_base": HOST},
            options={"battery_details": True},
        )
        hass = SimpleNamespace(data={"pylon_fh3x": {"e1": coordinator}} if loaded else {})
        return hass, entry, coordinator

    def _run(self, hass, entry):
        return asyncio.run(diagnostics.async_get_config_entry_diagnostics(hass, entry))

    def test_host_and_serial_numbers_never_appear(self):
        hass, entry, coordinator = self._setup()
        coordinator.identity_guard.observe(OTHER_SERIAL)  # a deviating reading
        text = json.dumps(self._run(hass, entry), default=str)
        for secret in (HOST, SERIAL, OTHER_SERIAL):
            self.assertNotIn(secret, text)
        self.assertIn("**REDACTED**", text)

    def test_content(self):
        hass, entry, _ = self._setup()
        result = self._run(hass, entry)
        self.assertEqual(result["integration_version"], "9.9.9")
        self.assertEqual(result["entry"]["data"]["port"], 502)
        self.assertEqual(result["entry"]["options"], {"battery_details": True})
        self.assertEqual(result["device"]["model"], "FH3X5KHY1PEU")
        self.assertEqual(result["connection"]["poll_interval_s"], 5)
        self.assertEqual(result["serial_number_check"], {
            "state": "confirmed", "serial_number_stored": True, "writes_blocked": False,
        })
        self.assertEqual(result["battery"], {
            "extended_statistics": True, "modules": 4, "cells": 128,
        })
        self.assertEqual(result["data"]["bms_soc"], 85)
        self.assertEqual(
            result["recent_warnings"]["other"][0]["message"],
            "The configured H3X answers again at **REDACTED**; resuming.",
        )
        self.assertEqual(len(result["recent_warnings"]["rejected_values"]), 1)

    def test_optional_block_states(self):
        hass, entry, _ = self._setup()
        blocks = self._run(hass, entry)["optional_blocks"]
        self.assertEqual(blocks["30600 (0x7788)"]["state"], "active")
        self.assertEqual(blocks["5376 (0x1500)"]["state"], "paused (no answer)")
        self.assertEqual(
            blocks["40937 (0x9FE9)"]["state"], "refused, will be tried again")
        self.assertEqual(blocks["40937 (0x9FE9)"]["failures_in_a_row"], 1)
        self.assertEqual(
            blocks["40932 (0x9FE4)"]["state"],
            "switched off (not supported by this firmware)",
        )
        self.assertIsNone(blocks["40932 (0x9FE4)"]["next_read_in_s"])
        self.assertTrue(0 < blocks["30600 (0x7788)"]["next_read_in_s"] <= 120)

    def test_serial_number_mismatch_is_reported(self):
        hass, entry, coordinator = self._setup()
        coordinator.identity_guard.observe(OTHER_SERIAL)
        coordinator.identity_guard.observe(OTHER_SERIAL)
        check = self._run(hass, entry)["serial_number_check"]
        self.assertEqual(check["state"], "another H3X answers")
        self.assertTrue(check["writes_blocked"])

    def test_integration_not_loaded(self):
        hass, entry, _ = self._setup(loaded=False)
        result = self._run(hass, entry)
        self.assertEqual(result["note"], "The integration is not loaded.")
        self.assertEqual(result["entry"]["data"]["host"], "**REDACTED**")
        self.assertNotIn(SERIAL, json.dumps(result))


if __name__ == "__main__":
    unittest.main()
