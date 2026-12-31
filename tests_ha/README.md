# Tests in a real Home Assistant

`tests/` replaces Home Assistant by small stubs. These tests load the
integration in a real Home Assistant and let it talk to a simulated H3X, so
they also catch faults in the interplay of polls, writes and unloading.

```bash
python -m pip install -r tests_ha/requirements.txt   # Python 3.14
python -m pytest tests_ha
```

* `test_baseline.py`: what 1.x does today, compared with `fixtures/`: the order
  of the Modbus requests, every entity (ID, unit, classes, attributes, value),
  the published values with their types, a cancelled write and a restart.
* `test_known_faults.py`: the known faults C01-C06. They are marked as expected
  failures; the run fails once a fault is repaired, until its marker is removed.
* `conftest.py`: the simulated H3X. For the integration, time stands still until
  a test calls `clock.advance()`.

A restructuring may not change `fixtures/`. After an intended change, store the
new results and check the difference in Git before committing:

```bash
UPDATE_FIXTURES=1 python -m pytest tests_ha
```

The tests use a few internal names: `_handle_refresh_interval` and
`_async_unsub_refresh` (Home Assistant's own), and of the coordinator `_pace_modbus`,
`async_write_register`, `data` and `AsyncModbusTcpClient`.

Not covered: real hardware, and replies that are damaged or arrive too late.
