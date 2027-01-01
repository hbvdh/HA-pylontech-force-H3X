"""What 1.x does today. A restructuring may not change any of this."""
import asyncio
from datetime import timedelta

from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    mock_restore_cache_with_extra_data,
)

from conftest import DOMAIN, NETWORK, Device, check_fixture, f32

DETAILS = {"battery_details": True}
CORE = [
    ("read", 2, 30100, 48), ("read", 2, 30183, 9), ("read", 2, 30156, 30),
    ("read", 2, 40400, 3), ("read", 2, 40848, 1), ("read", 2, 40901, 26),
    ("read", 1, 5123, 30),
]


def reads(requests):
    return [request for request in requests if request[0] == "read"]


async def settle(system):
    """Poll until every optional block and all cell parts are in."""
    await system.poll(12)


# T03 - order of the requests -------------------------------------------------

async def test_normal_poll_is_seven_requests(setup):
    system = await setup(DETAILS)
    await settle(system)
    requests = await system.requests()
    assert requests == CORE
    assert sum(request[3] for request in requests) == 147


async def test_request_order(setup, clock):
    """Start, slow blocks, refusals, silence and recovery, poll by poll."""
    result = {}
    for modules in (4, 7):
        NETWORK.device = Device(modules=modules)
        system = await setup(DETAILS, entry_id=f"modules{modules}")
        result[f"start, {modules} modules"] = [list(system.device.log)] + [
            await system.requests() for _ in range(12)
        ]
        clock.advance(301)
        result[f"after 5 minutes, {modules} modules"] = [
            await system.requests() for _ in range(3)]
        clock.advance(3601)
        result[f"after an hour, {modules} modules"] = [
            await system.requests() for _ in range(12)]
        await system.unload()

    NETWORK.device = Device()
    system = await setup(DETAILS, entry_id="faults")
    await settle(system)
    device = system.device

    device.refuse = {40937}
    polls = []
    for _ in range(4):
        clock.advance(301)
        polls.append(await system.requests())
    result["optional block refused, every 5 minutes"] = polls
    device.refuse = set()

    device.timeout = {30148}
    clock.advance(301)
    polls = [await system.requests() for _ in range(2)]
    device.timeout = set()
    clock.advance(301)
    polls.append(await system.requests())
    clock.advance(3301)
    polls.append(await system.requests())
    result["optional block silent, then after 5 and 60 minutes"] = polls
    await settle(system)

    device.timeout = {30156}
    result["one core block silent"] = [await system.requests() for _ in range(2)]
    device.timeout = {address for _, _, address, _ in CORE}
    polls, intervals = [], []
    for _ in range(4):
        polls.append(await system.requests())
        intervals.append(system.coordinator.update_interval)
    result["everything silent"] = polls
    assert intervals == [timedelta(seconds=5)] * 2 + [timedelta(seconds=60)] * 2
    device.timeout = set()
    result["recovery"] = [await system.requests() for _ in range(2)]
    assert system.coordinator.update_interval == timedelta(seconds=5)
    check_fixture("requests.json", result)


async def test_read_intervals(setup, clock):
    """Seconds after the start at which each slow block is read, for an hour."""
    system = await setup(DETAILS)
    moments = {}
    for second in range(0, 3700, 10):
        for _, unit, address, count in reads(await system.requests()):
            if ("read", unit, address, count) not in CORE:
                moments.setdefault(f"{unit}/{address}/{count}", []).append(second)
        clock.advance(10)
    check_fixture("intervals.json", moments)


# T15 and fixed values --------------------------------------------------------

async def test_entities_and_values(hass, setup, all_entities_enabled):
    """Every entity with its ID, unit, classes, attributes and value."""
    system = await setup(DETAILS)
    await settle(system)
    result = {}
    for entity in sorted(
        er.async_entries_for_config_entry(er.async_get(hass), system.entry.entry_id),
        key=lambda item: item.entity_id,
    ):
        state = hass.states.get(entity.entity_id)
        attributes = dict(state.attributes)
        value = state.state
        if entity.unique_id.endswith("_clock_drift"):
            value = "depends on the moment of the test"
        if "last_reset" in attributes:
            attributes["last_reset"] = "depends on the moment of the test"
        result[entity.entity_id] = {
            "unique_id": entity.unique_id,
            "category": entity.entity_category,
            "state": value,
            "attributes": attributes,
        }
    check_fixture("entities.json", result)


async def test_entities_off_by_default(hass, setup):
    system = await setup(DETAILS)
    entities = er.async_entries_for_config_entry(
        er.async_get(hass), system.entry.entry_id)
    check_fixture("disabled.json", {
        "disabled": sorted(e.entity_id for e in entities if e.disabled_by),
    })


async def test_published_values_and_types(setup):
    """The shared dictionary itself: exact values and Python types."""
    system = await setup(DETAILS)
    await settle(system)
    check_fixture("values.json", {
        key: [type(value).__name__, value]
        for key, value in sorted(system.coordinator.data.items())
        if key != "clock_drift"
    })


# T05 - one invalid value -----------------------------------------------------

async def test_one_invalid_value_drops_only_that_key(setup):
    system = await setup()
    await system.poll(2)
    before = dict(system.coordinator.data)
    system.device.put(2, 30182, [150])   # state of charge of 150 %
    await system.poll()
    assert before.keys() - system.coordinator.data.keys() == {"battery_soc"}
    assert system.state("battery_soc") == "unknown"
    assert system.state("total_grid_import") == "5000.0"


# T13 - cancelled caller ------------------------------------------------------

async def test_cancelled_call_still_finishes_the_write(setup):
    system = await setup()
    await system.poll()
    started = asyncio.Event()
    system.device.hook = lambda request: (
        started.set() if request[0] == "write" else None)
    task = system.call("charge_limit_soc", "set_value", value=80)
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    system.device.log.clear()
    await asyncio.sleep(0.05)
    assert system.device.writes == [(40902, 80)]
    assert system.device.log[0] == ("read", 2, 40902, 1)   # read back
    await system.poll()
    assert system.state("charge_limit_soc") == "80.0"


# T16 - restart ---------------------------------------------------------------

async def test_restart_gives_no_dip_and_no_double_count(
    hass, hass_storage, setup, clock
):
    now = dt_util.now(await dt_util.async_get_time_zone("Europe/Amsterdam"))
    start = {"start": 4990.0, "since": now.isoformat()}
    hass_storage[f"{DOMAIN}.period_energy.h3xentry"] = {
        "version": 1, "key": f"{DOMAIN}.period_energy.h3xentry",
        "data": {"serial": "SERIAL-AAA1", "starts": {
            "today": {"total_grid_import": {"id": now.strftime("%Y-%m-%d"), **start}},
            "this_month": {"total_grid_import": {"id": now.strftime("%Y-%m"), **start}},
        }},
    }
    entity_id = "sensor.h3x_total_grid_import"
    mock_restore_cache_with_extra_data(hass, [(
        State(entity_id, "5000.3"),
        {"native_value": 5000.3, "native_unit_of_measurement": "kWh"},
    )])
    system = await setup()
    await system.poll(2)
    assert system.entity_id("total_grid_import") == entity_id
    assert system.state("total_grid_import") == "5000.3"   # not 5000.0
    assert float(system.state("grid_import_today")) == 10.0
    assert float(system.state("grid_import_this_month")) == 10.0
    clock.advance(1800)   # 1 kWh in one poll would be refused as impossible
    system.device.put(2, 30156, f32(5001.0))
    await system.poll()
    assert system.state("total_grid_import") == "5001.0"
    assert float(system.state("grid_import_today")) == 11.0
