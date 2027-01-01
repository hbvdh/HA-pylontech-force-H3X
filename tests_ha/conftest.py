"""Tests in a real Home Assistant with a simulated H3X.

The simulated H3X keeps its registers, answers one request at a time and can
time out, refuse a block or be another device. Nothing here knows how the
integration is built inside; see README.md for the few exceptions.
"""
import asyncio
import json
import os
from pathlib import Path
import struct
import sys
import time as real_time
from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import pytest
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from pymodbus.exceptions import ConnectionException, ModbusIOException
from pytest_homeassistant_custom_component.common import MockConfigEntry

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import custom_components.pylon_fh3x.coordinator as coordinator_module  # noqa: E402
import custom_components.pylon_fh3x.diagnostics  # noqa: E402,F401

FIXTURES = Path(__file__).parent / "fixtures"
DOMAIN = "pylon_fh3x"
SERIAL = "SERIAL-AAA1"


def f32(value):
    return list(struct.unpack(">HH", struct.pack(">f", value)))


def i32(value):
    return list(struct.unpack(">HH", struct.pack(">i", value)))


def text(value, registers):
    return list(struct.unpack(f">{registers}H", value.encode().ljust(registers * 2, b"\0")))


class Device:
    """Register memory of one H3X, filled with fixed, plausible values."""

    def __init__(self, serial=SERIAL, grid_import=5000.0, modules=4):
        self.registers = {1: {}, 2: {}}
        self.log = []          # ("connect",) or (kind, unit, address, count/value)
        self.writes = []
        self.timeout = set()   # start addresses that give no answer
        self.refuse = set()    # start addresses that give a Modbus error reply
        self.refuse_code = 2   # its exception code: illegal data address
        self.hook = None       # called with each request, before the answer
        put = self.put
        put(2, 30010, text("Pylontech", 8) + text("FH3X5KHY1PEU", 8) + text(serial, 8))
        put(2, 30100, i32(3000))
        put(2, 30108, i32(-1000) + i32(250) + f32(12.5))
        put(2, 30115, [1])
        put(2, 30119, [3500, 41, 3400, 32])
        put(2, 30127, i32(2523) + f32(1000.0) + [2300, 135])
        put(2, 30140, [5000, 4000, 800, 5, 7, 12, 300, 350])
        put(2, 30148, [0, 0, 0, 0, 0])
        put(2, 30156, f32(grid_import) + f32(900.0) + [1, 1] + i32(-450) + [4000, 0xFFF5])
        put(2, 30166, [0, 0, 0, 0, 2301, 5001] + i32(120) + f32(700.0) + f32(600.0))
        put(2, 30180, f32(42.0) + [55])
        put(2, 30183, [43, 0, 0] + i32(-1000) + [0] * 4)
        put(2, 30872, [0] * 10)
        put(2, 40400, [0] + i32(-5000))
        put(2, 40848, [0])
        put(2, 40901, [0, 100, 10, 1])
        put(2, 40907, [4])
        for number in range(4):
            put(2, 40908 + 6 * number, [0, 8 << 8, 9 << 8, 1, 1000, 0x7F])
        put(2, 40932, [2026, 12 << 8 | 30, 12 << 8, 0])
        put(2, 40937, i32(5500))
        cells = modules * 32
        put(1, 5123, [4000, 0, 0, 250, 55, 100])
        put(1, 5136, [3350, 3340])
        put(1, 5152, [99])
        put(1, 0x1100 + 16, [3350, 3340])
        put(1, 0x1100 + 39, i32(8000) + i32(5000))
        put(1, 0x1100 + 54, [modules, cells])
        put(1, 0x1500, [3340 + cell % 10 for cell in range(cells)])
        put(1, 0x1800, [250 + cell % 5 for cell in range(cells)])

    def put(self, unit, address, values):
        for index, value in enumerate(values):
            self.registers[unit][address + index] = value

    def words(self, unit, address, count):
        return [self.registers[unit].get(address + i, 0) for i in range(count)]


class Response:
    def __init__(self, registers=None, exception_code=None):
        self.registers = registers
        self.exception_code = exception_code

    def isError(self):  # noqa: N802 - pymodbus name
        return self.exception_code is not None


class Network:
    """What answers at the address, and every client that was made for it."""

    def __init__(self):
        self.device = Device()
        self.clients = []

    @property
    def open_connections(self):
        return sum(client.connected for client in self.clients)


NETWORK = Network()


class FakeClient:
    """The part of AsyncModbusTcpClient (pymodbus 3.11.2+) that is used."""

    def __init__(self, *args, **kwargs):
        self.connected = False
        NETWORK.clients.append(self)

    async def connect(self):
        NETWORK.device.log.append(("connect",))
        self.connected = True
        NETWORK.most_open = max(NETWORK.most_open, NETWORK.open_connections)
        return True

    def close(self):
        self.connected = False

    async def _request(self, kind, unit, address, value):
        if not self.connected:
            raise ConnectionException("not connected")
        device = NETWORK.device
        request = (kind, unit, address, value)
        device.log.append(request)
        # A read returns what the registers hold now, however late it arrives.
        answer = device.words(unit, address, value) if kind == "read" else None
        if device.hook is not None and (wait := device.hook(request)) is not None:
            await wait
        await asyncio.sleep(0.001)
        if not self.connected:
            raise ConnectionException("connection closed")
        if address in device.timeout:
            raise ModbusIOException("no answer")
        return device, answer

    async def read_holding_registers(
        self, address, *, count=1, device_id=1, no_response_expected=False
    ):
        device, answer = await self._request("read", device_id, address, count)
        if address in device.refuse:
            return Response(exception_code=device.refuse_code)
        return Response(answer)

    async def write_register(
        self, address, value, *, device_id=1, no_response_expected=False
    ):
        device, _ = await self._request("write", device_id, address, value)
        device.writes.append((address, value))
        device.put(device_id, address, [value])
        return Response([value])

    async def write_registers(
        self, address, values, *, device_id=1, no_response_expected=False
    ):
        device, _ = await self._request("write", device_id, address, tuple(values))
        device.writes.append((address, list(values)))
        device.put(device_id, address, values)
        return Response(values)


class Clock:
    """Time for the integration only: it stands still until a test moves it."""

    def __init__(self):
        self.now = 100000.0

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture(autouse=True)
def simulated_h3x(enable_custom_integrations, monkeypatch, clock):
    """A fresh H3X for each test; pacing keeps its order but takes no time."""
    NETWORK.device = Device()
    NETWORK.clients = []
    NETWORK.most_open = 0
    monkeypatch.setattr(coordinator_module, "AsyncModbusTcpClient", FakeClient)

    async def no_pause(self, slave):
        await asyncio.sleep(0)
        self._last_modbus_slave = slave

    monkeypatch.setattr(
        coordinator_module.PylontechCoordinator, "_pace_modbus", no_pause
    )
    shifted = SimpleNamespace(
        **{name: getattr(real_time, name) for name in dir(real_time) if name[0] != "_"}
    )
    shifted.monotonic = clock.monotonic
    for name, module in list(sys.modules.items()):
        if name.startswith(f"custom_components.{DOMAIN}."):
            if getattr(module, "time", None) is real_time:
                monkeypatch.setattr(module, "time", shifted)
    return NETWORK


@pytest.fixture
def all_entities_enabled():
    """Also create the entities that are off by default."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        PropertyMock(return_value=True),
    ):
        yield


class System:
    """One loaded integration, driven poll by poll."""

    def __init__(self, hass, entry):
        self.hass = hass
        self.entry = entry

    @property
    def coordinator(self):
        return self.hass.data[DOMAIN][self.entry.entry_id]

    @property
    def device(self):
        return NETWORK.device

    async def poll(self, times=1):
        """Exactly what Home Assistant's own timer calls."""
        for _ in range(times):
            await self.start_poll()
        await self.hass.async_block_till_done()

    def start_poll(self):
        """One poll, not awaited. Home Assistant's own timer is stopped first:
        on a slow machine it would add a poll of its own halfway a test."""
        self.coordinator._async_unsub_refresh()
        return self.coordinator._handle_refresh_interval()

    async def requests(self, times=1):
        """The requests of the next poll(s), in order."""
        self.device.log.clear()
        await self.poll(times)
        return list(self.device.log)

    def entity_id(self, key):
        """Entity ID of a sensor key; keys are part of the unique ID."""
        found = [
            entity.entity_id
            for entity in er.async_entries_for_config_entry(
                er.async_get(self.hass), self.entry.entry_id
            )
            if entity.unique_id == f"{DOMAIN}_{self.unique_base}_{key}"
        ]
        assert len(found) == 1, (key, found)
        return found[0]

    @property
    def unique_base(self):
        from custom_components.pylon_fh3x.device import unique_id_base

        return unique_id_base(self.entry)

    def state(self, key):
        return self.hass.states.get(self.entity_id(key)).state

    def record(self, key):
        """List that receives every new state of one entity."""
        entity_id, seen = self.entity_id(key), []

        @callback
        def add(event):
            if event.data["entity_id"] == entity_id:
                seen.append(event.data["new_state"].state)

        self.hass.bus.async_listen("state_changed", add)
        return seen

    def call(self, key, service, **data):
        """Start a service call for an entity; returns the task."""
        entity_id = self.entity_id(key)
        return asyncio.ensure_future(
            self.hass.services.async_call(
                entity_id.split(".")[0], service,
                {"entity_id": entity_id, **data}, blocking=True,
            )
        )

    async def unload(self):
        assert await self.hass.config_entries.async_unload(self.entry.entry_id)
        await self.hass.async_block_till_done()


@pytest.fixture
async def setup(hass):
    """Load the integration; everything still loaded is unloaded afterwards."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    systems = []

    async def go(options=None, serial=SERIAL, entry_id="h3xentry", entry=None):
        if entry is None:
            entry = MockConfigEntry(
                domain=DOMAIN, title="H3X", entry_id=entry_id,
                data={"host": "10.0.0.5", "port": 502, "serial": serial},
                options=options or {},
            )
            entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        systems.append(System(hass, entry))
        return systems[-1]

    yield go
    for system in systems:
        if system.entry.entry_id in hass.data.get(DOMAIN, {}):
            await system.unload()
    for client in NETWORK.clients:
        client.close()


def check_fixture(name, value):
    """Compare with a stored result, or store it with UPDATE_FIXTURES=1."""
    path = FIXTURES / name
    value = json.loads(json.dumps(value))
    if os.environ.get("UPDATE_FIXTURES"):
        rows = ",\n".join(
            f"{json.dumps(key)}: {json.dumps(item, ensure_ascii=False)}"
            for key, item in value.items()
        )
        path.write_text("{\n" + rows + "\n}\n", encoding="utf-8")
        return
    stored = json.loads(path.read_text(encoding="utf-8"))
    assert value.keys() == stored.keys()
    for key, item in value.items():
        assert item == stored[key], key
