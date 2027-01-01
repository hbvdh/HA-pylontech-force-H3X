"""Writes, unloading and the faults C01-C06 that were found in 1.4.

The names C01-C06 refer to the review of 30 December 2026.
"""
import asyncio
import random

from homeassistant.exceptions import HomeAssistantError
import pytest

from conftest import NETWORK, Device, coordinator_module
from custom_components.pylon_fh3x.diagnostics import async_get_config_entry_diagnostics

DAY = 0x7F
PERIOD_1_ON = [1, 8 << 8, 11 << 8, 0, 500, DAY]
PERIOD_2_OFF = [0, 8 << 8, 11 << 8, 0, 500, DAY]


@pytest.mark.parametrize(("key", "service", "data", "during", "shown"), [
    ("charge_discharge_power", "set_value", {"value": 50}, 40901, "50.0"),
    ("ems_mode", "select_option", {"option": "User mode"}, 40901, "User mode"),
    ("heat_pump", "turn_on", {}, 40848, "on"),
    ("meter_export_power_max", "set_value", {"value": -3000}, 40400, "-3000.0"),
    ("period_4", "turn_on", {}, 40848, "on"),
])
async def test_c01_written_value_stays(setup, key, service, data, during, shown):
    system = await setup()
    await system.poll(12)
    if key == "ems_mode" and system.state(key) == shown:
        data, shown = {"option": "Self-Consumption"}, "Self-Consumption"
    states, tasks = system.record(key), []

    def hook(request):
        if request[0] == "read" and request[2] == during and not tasks:
            tasks.append(system.call(key, service, **data))

    system.device.hook = hook
    await system.poll()
    await tasks[0]
    await system.hass.async_block_till_done()
    system.device.hook = None
    await system.poll()
    assert [float(s) if s[-1].isdigit() else s for s in states] == [
        float(shown) if shown[-1].isdigit() else shown]


async def test_c01_schedule_content_stays(setup, all_entities_enabled):
    """The content of a schedule comes from a slow block of its own."""
    system = await setup()
    await system.poll(12)
    states, tasks = system.record("period_4_power"), []

    def hook(request):
        if request[2] == 40909 and not tasks:
            tasks.append(system.call("period_4_power", "set_value", value=40))

    system.device.hook = hook
    system.coordinator._optional_next_read[40909] = 0
    await system.poll()
    await tasks[0]
    await system.poll(3)
    assert states == ["40.0"]


@pytest.mark.parametrize("seed", range(6))
async def test_random_order_never_shows_an_older_value(
    setup, clock, all_entities_enabled, seed
):
    """Values only go up, so a state that goes down is an old one."""
    system = await setup()
    await system.poll(12)
    choose = random.Random(seed)
    value = {"charge_limit_soc": 50, "charge_discharge_power": 1,
             "meter_export_power_max": -4900, "period_4_power": 1}
    step = {"meter_export_power_max": 50}
    for key, start in value.items():
        await system.call(key, "set_value", value=start)
    await system.poll(2)
    states = {key: system.record(key) for key in value}
    tasks = []

    def hook(request):
        if choose.random() < 0.12 and len(tasks) < 40:
            key = choose.choice(list(value))
            value[key] += step.get(key, 1)
            tasks.append(system.call(key, "set_value", value=value[key]))
        return asyncio.sleep(0.002) if choose.random() < 0.2 else None

    system.device.hook = hook
    for _ in range(25):
        await system.poll()
        clock.advance(choose.choice([5, 5, 5, 301]))
    await asyncio.gather(*tasks)
    system.device.hook = None
    await system.poll(3)
    assert len(tasks) > 20
    for key, seen in states.items():
        numbers = [float(state) for state in seen]
        assert numbers == sorted(numbers), key
        assert float(system.state(key)) == value[key], key


async def test_written_value_is_shown_at_once(setup):
    """Home Assistant postpones the refresh after a second quick write."""
    system = await setup()
    await system.poll()
    for value in (80, 70, 60):
        system.device.log.clear()
        await system.call("charge_limit_soc", "set_value", value=value)
        assert system.state("charge_limit_soc") == f"{value}.0"
    assert ("read", 2, 40901, 26) not in system.device.log   # no poll yet


async def test_change_in_the_app_after_a_write_is_shown(setup):
    system = await setup()
    await system.poll()
    await system.call("charge_limit_soc", "set_value", value=80)
    system.device.put(2, 40902, [70])
    await system.poll()
    assert system.state("charge_limit_soc") == "70.0"


@pytest.mark.parametrize("arrived", [False, True])
async def test_write_with_an_unknown_result(setup, arrived):
    """Not repeated, not shown as done, and the next poll tells the truth."""
    system = await setup()
    await system.poll()
    device, sent = system.device, []

    def hook(request):
        if request[0] == "write":
            sent.append(request)
            device.timeout = {40902}   # no answer, also not when read back
            if arrived:
                device.put(2, 40902, [80])

    device.hook = hook
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await system.call("charge_limit_soc", "set_value", value=80)
    assert len(sent) == 1
    device.hook, device.timeout = None, set()
    await system.poll()
    assert system.state("charge_limit_soc") == ("80.0" if arrived else "100.0")


async def test_c02_one_bad_reading_is_no_reset(setup, clock):
    system = await setup({"battery_details": True})
    await system.poll(12)
    key = "bms_charge_energy_today"
    assert system.state(key) == "8.0"
    states = system.record(key)
    system.device.put(1, 0x1100 + 40, [0])
    clock.advance(301)
    await system.poll()
    system.device.put(1, 0x1100 + 40, [8000])
    await system.poll(3)
    assert "0.0" not in states
    assert system.state(key) == "8.0"


async def test_c02_midnight_is_confirmed_by_a_second_reading(setup, clock):
    system = await setup({"battery_details": True})
    await system.poll(12)
    states = system.record("bms_charge_energy_today")
    system.device.put(1, 0x1100 + 40, [0])
    clock.advance(301)
    requests = [await system.requests() for _ in range(4)]
    assert [("read", 1, 0x1100, 79) in poll for poll in requests] == [
        True, True, False, False]
    assert states == ["unknown", "0.0"]


async def test_c02_changing_nonsense_is_not_read_every_poll(setup, clock):
    system = await setup({"battery_details": True})
    await system.poll(12)
    states = system.record("bms_charge_energy_today")
    clock.advance(301)
    polls = []
    for value in (3000, 2000, 1000, 100, 50, 20, 10):
        system.device.put(1, 0x1100 + 40, [value])
        polls.append(("read", 1, 0x1100, 79) in await system.requests())
    assert polls == [True] * 4 + [False] * 3
    assert {s for s in states} <= {"unknown", "8.0"}


async def test_c03a_no_write_to_another_device(setup, clock):
    system = await setup()
    await system.poll(12)
    other = NETWORK.device = Device(serial="SERIAL-BBB2")
    tasks = []

    def hook(request):
        if request[2] == 30010 and not tasks:
            tasks.append(asyncio.ensure_future(
                system.coordinator.async_write_register(40901, 500)))

    other.hook = hook
    clock.advance(3601)
    await system.poll()
    await tasks[0]
    assert other.writes == []


async def test_c04_write_during_unload(setup):
    system = await setup()
    await system.poll()
    started = asyncio.Event()
    system.device.hook = lambda request: (
        started.set() if request[0] == "write" else None)
    task = asyncio.ensure_future(system.coordinator.async_write_register(40901, 500))
    await started.wait()
    await system.unload()
    await task
    assert NETWORK.open_connections == 0


async def test_c04_poll_during_unload(setup):
    system = await setup()
    await system.poll()
    started = asyncio.Event()
    system.device.hook = lambda request: (
        started.set() if request[2] == 30156 else None)
    task = asyncio.ensure_future(system.start_poll())
    await started.wait()
    await system.unload()
    await asyncio.gather(task, return_exceptions=True)
    assert NETWORK.open_connections == 0


async def test_c05_block_states(setup, clock):
    system = await setup()
    await system.poll(12)
    system.device.timeout = {30148}
    clock.advance(301)
    await system.poll()
    system.device.timeout = set()
    system.device.refuse = {40937}
    await system.poll()
    blocks = (await async_get_config_entry_diagnostics(
        system.hass, system.entry))["optional_blocks"]
    states = {address: next(
        block["state"] for name, block in blocks.items() if name.startswith(address)
    ) for address in ("30148", "40937")}
    assert states["30148"] == "paused (no answer)"
    assert not states["40937"].startswith("paused")


@pytest.mark.parametrize("phase", ["write", "read back", "after a lost answer"])
@pytest.mark.parametrize("bits", [16, 32])
async def test_c04_reload_in_each_phase_of_a_write(setup, phase, bits):
    """The write is finished first and there are never two connections."""
    system = await setup()
    await system.poll()
    address = 40901 if bits == 16 else 40401
    reached, answers = asyncio.Event(), []

    def hook(request):
        kind, _, requested, _ = request
        if requested != address or kind not in ("read", "write"):
            return None
        answers.append(kind)
        if phase == "after a lost answer" and answers == ["write"]:
            system.device.timeout = {address}
            return None
        system.device.timeout = set()
        if answers[-1] == ("write" if phase == "write" else "read"):
            reached.set()
            return asyncio.sleep(0.05)   # still busy while the reload starts
        return None

    system.device.hook = hook
    coordinator = system.coordinator
    write = (coordinator.async_write_register if bits == 16
             else coordinator.async_write_register_32bit)
    task = asyncio.ensure_future(write(address, 500))
    await reached.wait()
    assert await system.hass.config_entries.async_reload(system.entry.entry_id)
    # A lost answer means the simulated H3X did not take over the value.
    assert await task is (phase != "after a lost answer")
    await system.hass.async_block_till_done()
    assert NETWORK.most_open == 1
    assert NETWORK.open_connections == 1
    assert not NETWORK.clients[0].connected
    await system.unload()
    assert NETWORK.open_connections == 0


async def test_c04_write_that_hangs_does_not_hold_up_the_unload(
    setup, monkeypatch, caplog
):
    system = await setup()
    await system.poll()
    monkeypatch.setattr(coordinator_module, "WRITE_FINISH_TIMEOUT_S", 0.05)
    started, release = asyncio.Event(), asyncio.Event()

    def hook(request):
        if request[0] == "write":
            started.set()
            return release.wait()
        return None

    system.device.hook = hook
    task = asyncio.ensure_future(system.coordinator.async_write_register(40901, 500))
    await started.wait()
    await system.unload()
    assert "did not finish within" in caplog.text
    release.set()
    assert await task is False
    assert NETWORK.open_connections == 0


async def test_c04_nothing_is_sent_after_unload(setup):
    system = await setup()
    coordinator = system.coordinator
    await system.unload()
    system.device.log.clear()
    assert await coordinator.async_write_register(40901, 500) is False
    assert await coordinator.async_write_register_32bit(40401, 500) is False
    assert "being reloaded" in await coordinator.async_write_schedule(1, "enabled", True)
    assert await coordinator.safe_read(40901, 26, 2) is None
    assert system.device.log == []


async def test_c04_unload_during_a_poll_is_quiet(setup, caplog):
    system = await setup()
    await system.poll()
    started = asyncio.Event()

    def hook(request):
        if request[2] == 30156:
            started.set()
            return asyncio.sleep(0.02)
        return None

    system.device.hook = hook
    task = asyncio.ensure_future(system.start_poll())
    await started.wait()
    caplog.clear()
    await system.unload()
    await task
    assert [r for r in caplog.records if r.levelname in ("WARNING", "ERROR")] == []


async def _period_2(setup, on):
    system = await setup()
    await system.poll(12)
    system.device.put(2, 40908, PERIOD_1_ON + PERIOD_2_OFF[:0]
                      + ([0] if on else [1]) + PERIOD_2_OFF[1:])
    await system.poll()
    return system


async def test_c06_timeout_refuses_switching_on(setup):
    system = await _period_2(setup, on=True)
    system.device.timeout = {40908}
    with pytest.raises(HomeAssistantError, match="could not be read"):
        await system.call("period_2", "turn_on")
    assert system.device.writes == []


async def test_c06_busy_is_not_the_same_as_not_supported(setup):
    system = await _period_2(setup, on=True)
    system.device.refuse = {40908}
    system.device.refuse_code = 6
    with pytest.raises(HomeAssistantError, match="could not be read"):
        await system.call("period_2", "turn_on")
    assert system.device.writes == []


@pytest.mark.parametrize("failure", ["timeout", "refuse"])
async def test_changing_the_content_needs_a_reading(setup, failure):
    system = await _period_2(setup, on=True)
    setattr(system.device, failure, {40908})
    error = await system.coordinator.async_write_schedule(2, "power", 40)
    assert "could not be read" in error
    assert system.device.writes == []


# The rest of the schedule table in chapter 5.2 of the 2.0 design.

async def test_switching_on_an_overlap_is_refused(setup):
    system = await _period_2(setup, on=True)
    with pytest.raises(HomeAssistantError, match="overlap with period 1"):
        await system.call("period_2", "turn_on")
    assert system.device.writes == []


async def test_switching_on_when_the_block_is_refused_is_allowed(setup):
    system = await _period_2(setup, on=True)
    system.device.refuse = {40908}
    await system.call("period_2", "turn_on")
    assert (40914, 1) in system.device.writes


@pytest.mark.parametrize("failure", ["timeout", "refuse"])
async def test_switching_off_always_works(setup, failure):
    system = await _period_2(setup, on=False)
    setattr(system.device, failure, {40908})
    await system.call("period_2", "turn_off")
    assert system.device.writes == [(40914, 0)]
