"""DataUpdateCoordinator for Pylontech Force H3X."""
import asyncio
import logging
import math
import struct
import time
from collections import deque
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusException

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .const import (
    CONF_SERIAL, DOMAIN, DEFAULT_SCAN_INTERVAL, GRID_PROFILE_PREFIX, MANUFACTURER, MODEL,
)
from . import identity
from .identity import IdentityGuard
from .period_energy import PeriodEnergy
from .schedules import (
    SCHEDULE_FULL_BLOCK, decode_register, decode_schedules, encode_field,
    schedule_conflict, schedule_register,
)
from .validation import SLOW_COUNTERS, TelemetryValidator, VALUE_RANGES
from .telemetry_guard import TelemetryTransitionGuard

_LOGGER = logging.getLogger(__name__)

# How many recent warnings of each kind the diagnostics download shows.
RECENT_WARNINGS = 20


class RecentWarnings(logging.Handler):
    """Keep the last warnings of this integration for the diagnostics download.

    Attached to the integration's package logger while the entry is loaded.
    Rejected measurement values (validation) and everything else (Modbus
    reads and writes, optional blocks, serial number check) are kept apart,
    each limited to RECENT_WARNINGS entries. Nothing is written anywhere.
    """

    def __init__(self, maxlen: int = RECENT_WARNINGS) -> None:
        super().__init__(level=logging.WARNING)
        self.rejected_values: deque = deque(maxlen=maxlen)
        self.other: deque = deque(maxlen=maxlen)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = {
                "time": datetime.fromtimestamp(record.created).astimezone().isoformat(
                    timespec="seconds"
                ),
                "level": record.levelname,
                "source": record.name.rsplit(".", 1)[-1],
                "message": record.getMessage(),
            }
        except Exception:  # a broken log call must never break the integration
            return
        if record.name.endswith(".validation"):
            self.rejected_values.append(entry)
        else:
            self.other.append(entry)

# Retry-only thresholds, not hard limits for larger installations.
GRID_CURRENT_JUMP_RETRY_A = 50.0
GRID_CURRENT_INITIAL_RETRY_A = 100.0
GRID_CURRENT_RETRY_AGREEMENT_A = 10.0

# One request for registers 30100-30191 instead of three separate ones
# (30100/48, 30156/30, 30183/9). Fewer requests per poll means fewer chances
# for the dongle to return a late or mixed-up reply, and all values in the
# block come from the same moment. Falls back to the three small reads if the
# device refuses the larger one.
MAIN_BLOCK_ADDRESS = 30100
MAIN_BLOCK_COUNT = 92
MAIN_SLICE = slice(0, 48)        # 30100-30147
BATTERY_SLICE = slice(56, 86)    # 30156-30185
GRID_PHASE_SLICE = slice(83, 92) # 30183-30191
SINGLE_BLOCK_MAX_FAILURES = 3

# When the dongle stops answering, hammering it with reconnects does not help.
# A poll in which this many reads failed (each already retried once) counts as
# a bad poll; the rest of that poll is skipped, and after several bad polls in a
# row the poll interval is lengthened until the dongle answers again.
POLL_MAX_FAILED_READS = 3
BACKOFF_AFTER_BAD_POLLS = 3
BACKOFF_INTERVAL_S = 60

# ---------------------------------------------------------------------------
# Optional extra reads (device info, faults, AC-coupled PV, grid import limit)
# ---------------------------------------------------------------------------
# Every optional block has its own read interval below (0 = off).
#
# Safety rules for each optional block:
# - one attempt, no retry;
# - a Modbus exception reply (register not supported) counts as a failure,
#   without reconnecting; after OPTIONAL_MAX_FAILURES refusals in a row the
#   block is switched off until Home Assistant restarts (firmware without it);
# - NO answer (timeout / connection error) pauses the block at once for
#   OPTIONAL_PAUSE_S, because an unanswered request is what confuses the
#   dongle; after the pause one new attempt is made, and a success resumes
#   the normal interval;
# - while a block is paused or switched off its cached values are dropped, so
#   its sensors show unknown instead of a stale value;
# - optional failures never count towards the bad-poll backoff;
# - optional reads are skipped in any poll where a normal read failed.
ENABLE_OPTIONAL_READS = True   # master switch: False = all optional reads off

# Per block: interval in seconds between reads, 0 = off. The first read happens
# in the first healthy poll, after that at most once per interval. Longer
# intervals keep the bus free for the normal 5 s polls.

# Static device information: re-read hourly to pick up a firmware update.
READ_IDENTITY = 3600           # 30010/31  manufacturer, model, serial
READ_DEVICE_INFO_EXT = 3600    # 30036/43  PCS / AFCI firmware, rated power
READ_BMS_DEVICE_INFO = 3600    # 0x1000/31 (BMS, slave 1) BMS main / HMI version

# Settings and status. Fault/warning codes already come every 5 s with the
# 30100 block; these bits only tell which fault, so 5 minutes is enough.
READ_FAULT_BITS = 300          # 30148/5   fault bits, warning bits, fw update state
READ_SITE_LIMIT = 300          # 40937/2   grid import power limit
# Content of the four charge/discharge schedules (start, end, charge or
# discharge, power, weekdays). The on/off state of each schedule comes every
# 5 s with the 40901 block; the content only changes when someone edits it.
READ_SCHEDULES = 300           # 40909/23  schedule 1-4 details

# PCS extended monitor block (newer firmware, not in protocol V1.2; register
# map from the Pylontech Research integration). Read from the start of the
# block at 30600, as that integration does: EPS current per phase, extended
# fault/warning bits and AC-coupled PV per phase. A first test that started
# mid-block at 30626 (together with all other new blocks) confused the dongle.
# These values change slowly (EPS power itself comes every 5 s), so every
# 5 minutes keeps the extra load on the dongle small. In test.
READ_MONITOR_EXT = 300         # 30600/60  EPS current, extended bits, AC-coupled PV

# BMS system block (unit 1): summary of all cells and modules (which cell is
# highest/lowest, cell temperatures), BMS limits, status/alarm/error codes,
# module and cell count. Read from the block start, as the Pylontech Research
# integration does. Cell min/max and SOC already come every 5 s from the
# normal BMS read, so every 5 minutes is enough here. In test.
READ_BMS_SYSTEM = 300          # 0x1100/79 (BMS, slave 1)

# Individual cells (unit 1), from the BMS pile region as in the Pylontech
# Research library (detailed_bms, off by default there). One register per
# cell; the cell count comes from the 0x1100 block, so these need READ_BMS_SYSTEM.
# Exposed as one average sensor per block with all cells as an unrecorded
# attribute. A cell block is never read in the same poll as another optional
# block: it waits for a poll without one (5 s later), so the dongle never gets
# two extra BMS requests at once. A first attempt at the cell blocks (before
# these safety rules) made the dongle hang, so one block at a time: voltages
# first, temperatures once the voltages ran clean. In test.
READ_BMS_CELL_VOLTAGES = 900       # 0x1500/n (BMS, slave 1) cell voltages
READ_BMS_CELL_TEMPERATURES = 900   # 0x1800/n (BMS, slave 1) cell temperatures

# Grid profile (protection and active power settings of the grid standard),
# exception code history and the inverter clock. Settings change rarely, so
# the profile and the clock are read hourly. The profile is read only in the
# ranges that hold registers (gaps are skipped), each range a block of its own.
READ_GRID_PROFILE = 3600       # 40300/8, 40310/45, 40356/2, 40408/13, 40432/9
READ_EXCEPTION_CODES = 300     # 30872/10  last exception codes
READ_CLOCK = 3600              # 40932/4   inverter clock (local time)

# Logging: a successful optional read is logged at DEBUG (address, duration);
# enable debug logging for the integration to see every read. A failed read is
# always logged at WARNING.

OPTIONAL_MAX_FAILURES = 3
# A daily BMS counter that needs confirming (start, midnight) is read again in
# the next poll, at most this many times in a row; then at its own interval.
BMS_SYSTEM_MAX_RECHECKS = 3
# Unload or reload: how long a write that is already running may still take.
WRITE_FINISH_TIMEOUT_S = 10
# Pause after an unanswered optional read before the next single attempt.
OPTIONAL_PAUSE_S = 3600

IDENTITY_BLOCK = (30010, 31, 2)

# Serial number check (identity.py). A deviating serial number is read again
# after IDENTITY_CONFIRM_S before anything is concluded; while another device
# is confirmed, the serial number is re-read every IDENTITY_MISMATCH_RECHECK_S
# so the integration recovers by itself when the right H3X answers again.
IDENTITY_CONFIRM_S = 60
IDENTITY_MISMATCH_RECHECK_S = 300
DEVICE_INFO_EXT_BLOCK = (30036, 43, 2)
BMS_DEVICE_INFO_BLOCK = (0x1000, 31, 1)
FAULT_BITS_BLOCK = (30148, 5, 2)
SITE_LIMIT_BLOCK = (40937, 2, 2)
# Registers 40909-40931: per schedule start, end, mode, power, weekdays,
# with the on/off register of the next schedule in between (read with 40901).
SCHEDULE_BLOCK = (40909, 23, 2)
MONITOR_EXT_BLOCK = (30600, 60, 2)
BMS_SYSTEM_BLOCK = (0x1100, 79, 1)
GRID_PROFILE_BLOCKS = (
    (40300, 8, 2), (40310, 45, 2), (40356, 2, 2), (40408, 13, 2), (40432, 9, 2),
)
EXCEPTION_CODES_BLOCK = (30872, 10, 2)
CLOCK_BLOCK = (40932, 4, 2)
# Register count is the cell count reported by 0x1100 (96 on a 3-module FH3X,
# 128 with 4 modules, up to 224 with 7 modules on the three-phase FH3X).
BMS_CELL_VOLTAGES_ADDRESS = 0x1500
BMS_CELL_TEMPERATURES_ADDRESS = 0x1800
# Registers per read. Larger batteries are read in parts of whole modules
# (3 x 32 cells = 96 per part), one part per poll, so the dongle still never
# gets two extra BMS requests in one poll. 7 modules: 96 + 96 + 32.
BMS_CELL_MAX_REGISTERS = 120
# The voltage block ends where the temperature block starts (0x1800).
BMS_CELL_SPAN = BMS_CELL_TEMPERATURES_ADDRESS - BMS_CELL_VOLTAGES_ADDRESS
# All parts of one cell block must be read within this time to be combined;
# normally they are one poll (5 s) apart.
BMS_CELL_PARTS_MAX_AGE_S = 120


def cell_base_address(address: int) -> int:
    """Start of the cell block an address belongs to (itself otherwise)."""
    for base in (BMS_CELL_VOLTAGES_ADDRESS, BMS_CELL_TEMPERATURES_ADDRESS):
        if base <= address < base + BMS_CELL_SPAN:
            return base
    return address


def cell_parts(count: int, modules: int | None) -> list[tuple[int, int]]:
    """(offset, length) parts for a cell block, split on whole modules.

    With a known module count that divides the cell count, a part holds as
    many whole modules as fit in one read; otherwise plain 120-register parts.
    """
    per_part = BMS_CELL_MAX_REGISTERS
    if modules and modules > 0 and count % modules == 0:
        per_module = count // modules
        if 0 < per_module <= BMS_CELL_MAX_REGISTERS:
            per_part = per_module * (BMS_CELL_MAX_REGISTERS // per_module)
    return [
        (offset, min(per_part, count - offset))
        for offset in range(0, count, per_part)
    ]


def block_interval(block) -> int:
    """Read interval in seconds for a block, 0 = off.

    Looked up at call time so tests can patch the settings above.
    """
    if not ENABLE_OPTIONAL_READS:
        return 0
    setting = {
        IDENTITY_BLOCK[0]: "READ_IDENTITY",
        DEVICE_INFO_EXT_BLOCK[0]: "READ_DEVICE_INFO_EXT",
        BMS_DEVICE_INFO_BLOCK[0]: "READ_BMS_DEVICE_INFO",
        FAULT_BITS_BLOCK[0]: "READ_FAULT_BITS",
        SITE_LIMIT_BLOCK[0]: "READ_SITE_LIMIT",
        SCHEDULE_BLOCK[0]: "READ_SCHEDULES",
        MONITOR_EXT_BLOCK[0]: "READ_MONITOR_EXT",
        BMS_SYSTEM_BLOCK[0]: "READ_BMS_SYSTEM",
        BMS_CELL_VOLTAGES_ADDRESS: "READ_BMS_CELL_VOLTAGES",
        BMS_CELL_TEMPERATURES_ADDRESS: "READ_BMS_CELL_TEMPERATURES",
        EXCEPTION_CODES_BLOCK[0]: "READ_EXCEPTION_CODES",
        CLOCK_BLOCK[0]: "READ_CLOCK",
        **{b[0]: "READ_GRID_PROFILE" for b in GRID_PROFILE_BLOCKS},
    }.get(cell_base_address(block[0]))
    return max(0, int(globals()[setting])) if setting else 0


# Blocks switched together by the "extended battery statistics" option.
BATTERY_DETAIL_ADDRESSES = frozenset(
    (BMS_SYSTEM_BLOCK[0], BMS_CELL_VOLTAGES_ADDRESS, BMS_CELL_TEMPERATURES_ADDRESS)
)


_GRID_PHASE_KEYS = (
    "grid_current_r", "grid_current_s", "grid_current_t",
    "grid_power_r", "grid_power_s", "grid_power_t",
)

BATTERY_STATUS_MAP = {
    0: "Sleep",
    1: "Charging",
    2: "Discharging",
    3: "Idle",
    4: "Standby",
    5: "Run",
    6: "Fault",
    7: "Offline",
}

# =========================================================
# Modbus register decoding helpers
# =========================================================
def get_16bit_uint(regs, idx):
    return regs[idx]

def get_16bit_int(regs, idx):
    return struct.unpack('>h', struct.pack('>H', regs[idx]))[0]

def get_32bit_int(regs, idx):
    return struct.unpack('>i', struct.pack('>HH', regs[idx], regs[idx+1]))[0]

def get_32bit_float(regs, idx):
    return struct.unpack('>f', struct.pack('>HH', regs[idx], regs[idx+1]))[0]


def _decode_main_sample(regs):
    return {
        "ac_total_power": get_32bit_int(regs, 0),
        "grid_total_power": get_32bit_int(regs, 8),
        "pv1_voltage": get_16bit_uint(regs, 19) * 0.1,
        "pv1_current": get_16bit_uint(regs, 20) * 0.1,
        "pv2_voltage": get_16bit_uint(regs, 21) * 0.1,
        "pv2_current": get_16bit_uint(regs, 22) * 0.1,
        "pv3_voltage": get_16bit_uint(regs, 23) * 0.1,
        "pv3_current": get_16bit_uint(regs, 24) * 0.1,
        "pv_total_power": get_32bit_int(regs, 27),
        "ac_frequency": get_16bit_uint(regs, 40) * 0.01,
        "inverter_temperature": get_16bit_int(regs, 46) * 0.1,
        "heatsink_temperature": get_16bit_int(regs, 47) * 0.1,
    }


def _decode_grid_phase_sample(regs):
    return {
        "grid_current_r": get_16bit_int(regs, 0) * 0.1,
        "grid_current_s": get_16bit_int(regs, 1) * 0.1,
        "grid_current_t": get_16bit_int(regs, 2) * 0.1,
        "grid_power_r": get_32bit_int(regs, 3),
        "grid_power_s": get_32bit_int(regs, 5),
        "grid_power_t": get_32bit_int(regs, 7),
    }


def _decode_battery_sample(regs):
    return {
        "battery_power": get_32bit_int(regs, 6),
        "battery_voltage": get_16bit_uint(regs, 8) * 0.1,
        "battery_current": get_16bit_int(regs, 9) * 0.1,
        "battery_soc": get_16bit_uint(regs, 26),
    }


def _ascii(regs, idx, count):
    raw = b"".join(struct.pack(">H", regs[i]) for i in range(idx, idx + count))
    return raw.replace(b"\x00", b"").decode("ascii", errors="ignore").strip()


def _version_4(regs, idx):
    """Two registers as four bytes: V1.0.0.43 (PCS / AFCI firmware)."""
    raw = struct.pack(">HH", regs[idx], regs[idx + 1])
    return "V" + ".".join(str(part) for part in raw)


def _version_2(reg):
    """One register as two bytes: V0.3 (BMS main / HMI version)."""
    return f"V{reg >> 8}.{reg & 0xFF}"


def decode_identity(regs):
    """PCS 30010-30040: identity strings."""
    return {
        "manufacturer": _ascii(regs, 0, 8),
        "model": _ascii(regs, 8, 8),
        "serial": _ascii(regs, 16, 8),
    }


def decode_device_info_ext(regs):
    """PCS 30036-30078: firmware versions and ratings."""
    return {
        "pcs_max_output_power": get_16bit_uint(regs, 0),
        "pcs_software_version": _version_4(regs, 3),
        "pcs_afci_firmware_version": _version_4(regs, 25),
        "pcs_parallel_machine_count": get_16bit_uint(regs, 35),
        "pcs_safety_type": get_16bit_uint(regs, 9),                # 30045
    }


def decode_bms_device_info(regs):
    """BMS 0x1000-0x101E (unit 1): BMS firmware versions and model."""
    return {
        "bms_main_version": _version_2(regs[10]),
        "bms_hmi_version": _version_2(regs[30]),
        "bms_product_model": _ascii(regs, 14, 16),
    }


def decode_fault_bits(regs):
    """PCS 30148-30152."""
    return {
        "fault_bits": (regs[0] << 16) | regs[1],
        "warning_bits": (regs[2] << 16) | regs[3],
        "firmware_update_state": regs[4],
    }


def decode_monitor_ext(regs):
    """PCS 30600-30659 (extended monitor block)."""
    acc = [get_32bit_int(regs, i) for i in (54, 56, 58)]   # 30654/56/58
    return {
        "eps_current_r": regs[0] * 0.1,                       # 30600
        "eps_current_s": regs[1] * 0.1,                       # 30601
        "eps_current_t": regs[2] * 0.1,                       # 30602
        "fault_bits_extended": (regs[26] << 16) | regs[27],   # 30626
        "warning_bits_extended": (regs[28] << 16) | regs[29], # 30628
        "acc_power_r": acc[0],
        "acc_power_s": acc[1],
        "acc_power_t": acc[2],
        "acc_power_total": sum(acc),
    }


def _u32(regs, idx):
    return (regs[idx] << 16) | regs[idx + 1]


def decode_bms_system(regs):
    """BMS 0x1100-0x114E (unit 1): cell/module summary, limits and status.

    Values already read every poll from the pile block (voltage, SOC,
    temperature, cycles, SOH, cell min/max) are deliberately not repeated.
    """
    cell_max = regs[16]   # mV
    cell_min = regs[17]
    values = {
        "bms_basic_status": regs[0],
        "bms_protection_status": regs[1],
        "bms_alarm_status_1": regs[2],
        "bms_alarm_status_2": regs[78],
        "bms_max_charge_voltage": regs[9] * 0.1,
        "bms_max_charge_current": _u32(regs, 10) * 0.01,
        "bms_min_discharge_voltage": regs[12] * 0.1,
        "bms_max_discharge_current": get_32bit_int(regs, 13) * 0.01,
        "bms_cell_voltage_delta": cell_max - cell_min,
        "bms_cell_voltage_max_cell": regs[18],
        "bms_cell_voltage_min_cell": regs[19],
        "bms_cell_temperature_max": get_16bit_int(regs, 20) * 0.1,
        "bms_cell_temperature_min": get_16bit_int(regs, 21) * 0.1,
        "bms_cell_temperature_max_cell": regs[22],
        "bms_cell_temperature_min_cell": regs[23],
        "bms_module_voltage_max": regs[24] * 0.01,
        "bms_module_voltage_min": regs[25] * 0.01,
        "bms_module_voltage_max_module": regs[26],
        "bms_module_voltage_min_module": regs[27],
        "bms_module_temperature_max": get_16bit_int(regs, 28) * 0.1,
        "bms_module_temperature_min": get_16bit_int(regs, 29) * 0.1,
        "bms_remaining_energy": _u32(regs, 33) / 1000,
        "bms_force_charge_request": regs[47],
        "bms_balance_charge_request": regs[48],
        "bms_error_code_1": _u32(regs, 50),
        "bms_error_code_2": _u32(regs, 52),
        "bms_module_count": regs[54],
        "bms_cell_count": regs[55],
        "bms_charge_forbidden": regs[56],
        "bms_discharge_forbidden": regs[57],
        # Daily counters (Wh), reset by the BMS at its midnight. Documented
        # for the pile block (0x1427-0x142A); same offsets here, as for
        # remaining energy (0x21).
        "bms_charge_energy_today": _u32(regs, 39) / 1000,
        "bms_discharge_energy_today": _u32(regs, 41) / 1000,
        # 0x1148-0x114D: not in the V1.2 protocol document; layout from the
        # Pylontech Research register map. Checked against live values.
        "bms_insulation_resistance": regs[72],       # kOhm
        "bms_insulation_error_level": regs[73],
        "bms_terminal_temperature_max": get_16bit_int(regs, 74) * 0.1,
        "bms_terminal_temperature_min": get_16bit_int(regs, 75) * 0.1,
        "bms_terminal_temperature_max_channel": regs[76],
        "bms_terminal_temperature_min_channel": regs[77],
    }
    # BMS firmware that does not fill these registers returns all zeros. A
    # terminal at exactly 0.0 degC, or 0 kOhm insulation (a dead short to
    # earth) with no error level, is not a measurement: leave them unknown.
    if not any(regs[74:78]):
        for key in ("max", "min", "max_channel", "min_channel"):
            values.pop(f"bms_terminal_temperature_{key}")
    if not regs[72] and not regs[73]:
        values.pop("bms_insulation_resistance")
        values.pop("bms_insulation_error_level")
    return values


def decode_bms_cell_voltages(regs):
    """BMS 0x1500 (unit 1): one register per cell, mV."""
    if not regs or any(not 1000 <= r <= 5000 for r in regs):
        raise ValueError(f"cell voltage outside 1.000-5.000 V: {list(regs)}")
    cells = [round(r * 0.001, 3) for r in regs]
    return {
        "bms_cell_voltages": cells,
        "bms_cell_voltage_avg": round(sum(regs) / len(regs) * 0.001, 4),
    }


def decode_bms_cell_temperatures(regs):
    """BMS 0x1800 (unit 1): one register per cell, signed 0.1 degC."""
    temps = [round(get_16bit_int(regs, i) * 0.1, 1) for i in range(len(regs))]
    if not temps or any(not -40 <= t <= 100 for t in temps):
        raise ValueError(f"cell temperature outside -40-100 degC: {list(regs)}")
    return {
        "bms_cell_temperatures": temps,
        "bms_cell_temperature_avg": round(sum(temps) / len(temps), 2),
    }


# Grid profile registers: (address, attribute, scale, unit, registers).
# U32 values (two registers) are times in ms. Our own names and grouping.
GRID_PROFILE_FIELDS = (
    (40300, "first_connect_voltage_max_v", 0.1, 1),
    (40301, "first_connect_voltage_min_v", 0.1, 1),
    (40302, "first_connect_frequency_max_hz", 0.01, 1),
    (40303, "first_connect_frequency_min_hz", 0.01, 1),
    (40304, "first_connect_check_time_ms", 1, 2),
    (40306, "first_connect_delay_s", 1, 1),
    (40307, "first_connect_ramp_pct_per_min", 0.1, 1),
    (40310, "overvoltage_1_v", 0.1, 1), (40311, "overvoltage_1_trip_ms", 1, 2),
    (40313, "overvoltage_2_v", 0.1, 1), (40314, "overvoltage_2_trip_ms", 1, 2),
    (40316, "overvoltage_3_v", 0.1, 1), (40317, "overvoltage_3_trip_ms", 1, 2),
    (40319, "undervoltage_1_v", 0.1, 1), (40320, "undervoltage_1_trip_ms", 1, 2),
    (40322, "undervoltage_2_v", 0.1, 1), (40323, "undervoltage_2_trip_ms", 1, 2),
    (40325, "undervoltage_3_v", 0.1, 1), (40326, "undervoltage_3_trip_ms", 1, 2),
    (40328, "overfrequency_1_hz", 0.01, 1), (40329, "overfrequency_1_trip_ms", 1, 2),
    (40331, "overfrequency_2_hz", 0.01, 1), (40332, "overfrequency_2_trip_ms", 1, 2),
    (40334, "overfrequency_3_hz", 0.01, 1), (40335, "overfrequency_3_trip_ms", 1, 2),
    (40337, "underfrequency_1_hz", 0.01, 1), (40338, "underfrequency_1_trip_ms", 1, 2),
    (40340, "underfrequency_2_hz", 0.01, 1), (40341, "underfrequency_2_trip_ms", 1, 2),
    (40343, "underfrequency_3_hz", 0.01, 1), (40344, "underfrequency_3_trip_ms", 1, 2),
    (40346, "voltage_10min_mean_v", 0.1, 1),
    (40347, "voltage_10min_mean_trip_ms", 1, 2),
    (40349, "reconnect_voltage_max_v", 0.1, 1),
    (40350, "reconnect_voltage_min_v", 0.1, 1),
    (40351, "reconnect_frequency_max_hz", 0.01, 1),
    (40352, "reconnect_frequency_min_hz", 0.01, 1),
    (40353, "reconnect_check_time_ms", 1, 2),
    (40356, "reconnect_delay_s", 1, 1),
    (40357, "reconnect_ramp_pct_per_min", 0.1, 1),
    (40408, "power_increase_rate_pct_per_min", 0.1, 1),
    (40409, "power_decrease_rate_pct_per_min", 0.1, 1),
    (40410, "fixed_active_power_pct", 1, 1),
    (40411, "overfrequency_response", 1, 1),
    (40412, "fixed_active_power_response_s", 1, 1),
    (40413, "overfrequency_response_mode", 1, 1),
    (40414, "overfrequency_response_start_hz", 0.01, 1),
    (40415, "overfrequency_response_stop_hz", 0.01, 1),
    (40416, "overfrequency_drop_rate_pct_per_min", 0.1, 1),
    (40417, "overfrequency_response_back_hz", 0.01, 1),
    (40418, "overfrequency_recovery_rate_pct_per_min", 0.1, 1),
    (40419, "overfrequency_response_delay_s", 1, 1),
    (40420, "overfrequency_recovery_delay_s", 1, 1),
    (40432, "underfrequency_response", 1, 1),
    (40433, "underfrequency_response_mode", 1, 1),
    (40434, "underfrequency_response_start_hz", 0.01, 1),
    (40435, "underfrequency_response_stop_hz", 0.01, 1),
    (40436, "underfrequency_response_back_hz", 0.01, 1),
    (40437, "underfrequency_response_delay_s", 1, 1),
    (40438, "underfrequency_recovery_delay_s", 1, 1),
    (40439, "underfrequency_increase_rate_pct_per_min", 0.1, 1),
    (40440, "underfrequency_decrease_rate_pct_per_min", 0.1, 1),
)
_MODES = {1: "hysteresis", 2: "no hysteresis"}
_ON_OFF = {0: "off", 1: "on"}


def decode_grid_profile(block):
    """Decoder for one grid profile block: flat 'grid_profile_*' keys."""
    start, count, _ = block

    def decode(regs):
        values = {}
        for address, name, scale, size in GRID_PROFILE_FIELDS:
            offset = address - start
            if not 0 <= offset <= count - size:
                continue
            raw = (regs[offset] << 16) | regs[offset + 1] if size == 2 else regs[offset]
            if name.endswith("_response"):
                value = _ON_OFF.get(raw, raw)
            elif name.endswith("_mode"):
                value = _MODES.get(raw, raw)
            elif scale == 1:
                value = raw
            else:
                value = round(raw * scale, 3)
            values[GRID_PROFILE_PREFIX + name] = value
        return values

    return decode


def decode_exception_codes(regs):
    """PCS 30872-30881: the last ten exception codes (0 = empty)."""
    return {"exception_codes": list(regs)}


def decode_site_limit(regs):
    """PCS 40937-40938: grid import power limit (U32, W)."""
    return {"grid_import_power_limit": (regs[0] << 16) | regs[1]}


def _decode_single_block_sample(regs):
    """Decode the sanity-check values of the combined 30100-30191 block."""
    return {
        **_decode_main_sample(regs[MAIN_SLICE]),
        **_decode_battery_sample(regs[BATTERY_SLICE]),
        **_decode_grid_phase_sample(regs[GRID_PHASE_SLICE]),
    }


def _task_cancelled() -> bool:
    """True when the running task (the poll) is being cancelled.

    pymodbus catches the CancelledError of an awaited request and raises
    ModbusIOException("Request cancelled outside library") instead, e.g. when
    Home Assistant stops or the entry reloads mid-poll. The cancel request is
    still pending on the task, so it can be detected here.
    """
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


# Writable settings: register -> (block it is read with, key, decoder).
WRITABLE_VALUES = {
    40401: (40400, "meter_export_power_max", lambda regs: get_32bit_int(regs, 0)),
    40848: (40848, "heat_pump", lambda regs: get_16bit_uint(regs, 0)),
    40901: (40901, "charge_discharge_power", lambda regs: get_16bit_int(regs, 0)),
    40902: (40901, "charge_limit_soc", lambda regs: get_16bit_uint(regs, 0)),
    40903: (40901, "discharge_limit_soc", lambda regs: get_16bit_uint(regs, 0)),
    40907: (40901, "ems_mode", lambda regs: str(get_16bit_uint(regs, 0))),
}


def written_value(address, words) -> tuple[int, str, object] | None:
    """(block, key, value) as a poll would publish these written registers."""
    if address in WRITABLE_VALUES:
        block, key, decode = WRITABLE_VALUES[address]
        return block, key, decode(words)
    schedule = decode_register(address, words[0])
    if schedule is None:
        return None
    field, key, value = schedule
    return (40901 if field == "enabled" else SCHEDULE_BLOCK[0]), key, value


def _is_refusal(response) -> bool:
    """True when the H3X answered that it does not know these registers.

    Modbus exception codes 1-3: illegal function, address or value. Others,
    such as busy (6), say nothing about what the firmware supports.
    """
    return (
        response is not None
        and response.isError()
        and getattr(response, "exception_code", None) in (None, 1, 2, 3)
    )


async def _modbus_read(client, address, count, target_id):
    
    try:
        return await client.read_holding_registers(address=address, count=count, slave=target_id)
    except TypeError:
        pass
    try:
        return await client.read_holding_registers(address=address, count=count, unit=target_id)
    except TypeError:
        pass
    return await client.read_holding_registers(address=address, count=count, device_id=target_id)


class IdentityMismatch(UpdateFailed):
    """Another H3X than the configured one answers; waiting for the user."""


class PylontechCoordinator(DataUpdateCoordinator):
    """Coordinate Modbus reads and writes for the inverter."""

    def __init__(
        self,
        hass: HomeAssistant,
        host: str,
        port: int,
        battery_details: bool = False,
    ) -> None:
        self.client = AsyncModbusTcpClient(
            host=host,
            port=port,
            timeout=5,
            retries=0,
            # pymodbus reconnects on its own by default. This coordinator
            # decides when to (re)connect (retry, backoff), and the dongle
            # accepts only one Modbus client, so a second reconnect loop in
            # the background must not exist.
            reconnect_delay=0,
        )
        self.host = host
        # Extended battery statistics (0x1100, 0x1500, 0x1800), set via
        # Configure in the UI. Off: these blocks are never read.
        self.battery_details = battery_details
        self._validator = TelemetryValidator()
        self._transition_guard = TelemetryTransitionGuard()
        self._modbus_lock = asyncio.Lock()
        # Writes run in their own task so a cancelled caller cannot break off
        # a Modbus transaction halfway (see _run_write).
        self._write_tasks: set[asyncio.Task] = set()
        # Unloading: no new writes or reads. Closed: never connect again, the
        # dongle accepts one client and a reload needs that place.
        self._closing = False
        self._closed = False
        # Order of readings and confirmed writes, counted while holding the
        # lock. A poll that read a block before a write must not publish the
        # old value after it (see _merge_confirmed_writes).
        self._sequence = 0
        self._block_sequence: dict[int, int] = {}  # last valid answer used
        self._confirmed_writes: dict[str, tuple] = {}  # key: (number, block, value)
        # One schedule change at a time: each one reads all schedules first.
        self._schedule_lock = asyncio.Lock()
        self._last_modbus_slave = None
        self._last_valid_grid_currents = {}
        # Off by default: the combined read caused errors on a live system.
        # The code path stays available for testing (set to True to enable).
        self.use_single_block_read = False
        self._single_block_failures = 0
        self._bad_polls = 0
        self._failed_reads_this_poll = 0
        self._optional_reads_this_poll = 0
        self._in_poll = False

        # Optional reads: static device info, slow blocks and their cache.
        self.device_identity: dict = {}
        self._optional_failures: dict[int, int] = {}
        self._optional_disabled: set[int] = set()
        self._optional_paused: set[int] = set()  # no answer last time
        self._optional_next_read: dict[int, float] = {}
        self._slow_values: dict = {}
        self._optional_keys: dict[int, set] = {}  # value keys per block
        # Last cell count from 0x1100, kept while that block is paused.
        self._bms_cell_count: int | None = None
        self._bms_module_count: int | None = None
        self._cell_count_warned = False
        self._bms_system_rechecks = 0
        # Cell block parts read so far: {base: {offset: (time, registers)}}.
        self._cell_parts: dict[int, dict[int, tuple[float, list]]] = {}
        self._cell_round_open: set[int] = set()  # cell blocks half read
        self._cell_part_failed: set[int] = set()  # parts that failed last time
        # Published cell values per block: {base: (time, keys)}.
        self._cell_published: dict[int, tuple[float, set]] = {}
        # Serial number check; __init__.py fills in the stored serial number.
        self.identity_guard = IdentityGuard()
        # Recent warnings for the diagnostics download (see RecentWarnings).
        self.recent_warnings = RecentWarnings()
        # Energy per day and month; __init__.py loads the stored start values
        # and sets the function that stores new ones.
        self.period_energy = PeriodEnergy()
        self.save_period_energy = None

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=DEFAULT_SCAN_INTERVAL),
        )

    async def async_close(self) -> None:
        """Unload: let running writes finish, then close for good.

        New writes and reads are refused from here on. A running poll stops
        before its next request.
        """
        self._closing = True
        await self.async_shutdown()  # no new polls, also not after a write
        if self._write_tasks:
            _, unfinished = await asyncio.wait(
                set(self._write_tasks), timeout=WRITE_FINISH_TIMEOUT_S
            )
            if unfinished:
                _LOGGER.warning(
                    "%s write(s) to the H3X did not finish within %s s while "
                    "unloading; their result is unknown",
                    len(unfinished), WRITE_FINISH_TIMEOUT_S,
                )
        self.close_client()

    async def _connect(self) -> bool:
        """Open the connection, unless the integration was unloaded."""
        if self._closed:
            return False
        connected = await self.client.connect()
        if self._closed:  # unloaded while connecting
            self.client.close()
            return False
        return connected

    def close_client(self) -> None:
        """Close the Modbus connection for good (unload or failed setup).

        Always called, also when not connected: that stops anything pymodbus
        may still have pending, so the dongle's single client slot is freed.
        """
        self._closing = self._closed = True
        try:
            self.client.close()
        except Exception as err:  # closing must never break unload
            _LOGGER.debug("Error while closing the Modbus client: %s", err)
        self._last_modbus_slave = None

    async def _pace_modbus(self, slave: int) -> None:
        """Apply request pacing, with extra delay when switching slaves."""
        if (
            self._last_modbus_slave is not None
            and self._last_modbus_slave != slave
        ):
            delay = 0.2
        else:
            delay = 0.1

        await asyncio.sleep(delay)
        self._last_modbus_slave = slave

    def _interval(self, block) -> int:
        """Read interval for a block, 0 when off (also via the battery option)."""
        if (
            cell_base_address(block[0]) in BATTERY_DETAIL_ADDRESSES
            and not self.battery_details
        ):
            return 0
        return block_interval(block)

    @property
    def bms_system_enabled(self) -> bool:
        """True when the BMS system block (0x1100) is read at all."""
        return self._interval(BMS_SYSTEM_BLOCK) > 0

    @property
    def bms_cell_voltages_enabled(self) -> bool:
        """True when the cell voltages (0x1500) are read at all."""
        return self.bms_system_enabled and self._interval(
            (BMS_CELL_VOLTAGES_ADDRESS, 0, 1)
        ) > 0

    @property
    def bms_cell_temperatures_enabled(self) -> bool:
        """True when the cell temperatures (0x1800) are read at all."""
        return self.bms_system_enabled and self._interval(
            (BMS_CELL_TEMPERATURES_ADDRESS, 0, 1)
        ) > 0

    def _cell_blocks(self, base):
        """Read blocks (address, count, 1) for a cell block, in parts.

        Empty when the cell count is not usable.
        """
        count = self._bms_cell_count
        if not count:
            return []
        if count > BMS_CELL_SPAN:
            if not self._cell_count_warned:
                self._cell_count_warned = True
                _LOGGER.warning(
                    "BMS reports %s cells; more than %s cells is not supported, "
                    "cell blocks are skipped",
                    count, BMS_CELL_SPAN,
                )
            return []
        return [
            (base + offset, length, 1)
            for offset, length in cell_parts(count, self._bms_module_count)
        ]

    def _combine_cell_parts(self, base, blocks, decode) -> dict | None:
        """Decoded values once every part is in and recent enough, else None."""
        parts = self._cell_parts.get(base, {})
        offsets = [address - base for address, _, _ in blocks]
        if any(offset not in parts for offset in offsets):
            return None
        times = [parts[offset][0] for offset in offsets]
        if max(times) - min(times) > BMS_CELL_PARTS_MAX_AGE_S:
            return None
        registers = [r for offset in offsets for r in parts[offset][1]]
        if len(registers) != self._bms_cell_count:
            return None
        try:
            return decode(registers)
        except (IndexError, ValueError) as err:
            _LOGGER.warning("Cell block %s: parts not usable (%s)", base, err)
            return None

    @property
    def eps_current_enabled(self) -> bool:
        """True when the 30600 block (EPS current) is read at all."""
        return self._interval(MONITOR_EXT_BLOCK) > 0

    @property
    def ac_coupled_pv_enabled(self) -> bool:
        """True when the 30600 block (AC-coupled PV) is read at all."""
        return self._interval(MONITOR_EXT_BLOCK) > 0

    # ------------------------------------------------------------------
    # Serial number check
    # ------------------------------------------------------------------
    @property
    def _identity_issue_id(self) -> str | None:
        entry = getattr(self, "config_entry_ref", None)
        return f"identity_mismatch_{entry.entry_id}" if entry is not None else None

    def _store_serial(self, serial: str) -> None:
        """Remember the serial number in the config entry (no reload)."""
        entry = getattr(self, "config_entry_ref", None)
        if entry is None or self.hass is None:
            return
        try:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_SERIAL: serial}
            )
        except Exception as err:  # never let bookkeeping break polling
            _LOGGER.warning("Could not store the H3X serial number: %s", err)

    def _set_identity_issue(self, found: str | None) -> None:
        """Create (found) or remove (None) the Repair issue."""
        issue_id = self._identity_issue_id
        if issue_id is None or self.hass is None:
            return
        try:
            from homeassistant.helpers import issue_registry as ir

            if found is None:
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)
                return
            entry = self.config_entry_ref
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="identity_mismatch",
                translation_placeholders={
                    "host": str(self.host),
                    "expected": str(self.identity_guard.expected),
                    "found": found,
                },
                data={"entry_id": entry.entry_id, "serial": found},
            )
        except Exception as err:  # never let the notification break polling
            _LOGGER.warning("Could not update the H3X Repair issue: %s", err)

    def _check_identity(self, serial) -> bool:
        """Judge a serial number reading; True when the device is accepted."""
        guard = self.identity_guard
        result = guard.observe(serial)
        address = IDENTITY_BLOCK[0]
        now = time.monotonic()
        if result == identity.IGNORED:
            _LOGGER.debug("Serial number %r not usable for the device check", serial)
        elif result == identity.PENDING:
            # Read it once more soon, before concluding anything.
            self._optional_next_read[address] = now + IDENTITY_CONFIRM_S
            if guard.expected is not None:
                _LOGGER.warning(
                    "The device at %s reported another serial number than the "
                    "configured H3X; checking again in %s s. Writes are refused "
                    "until this is cleared up.",
                    self.host, IDENTITY_CONFIRM_S,
                )
        elif result == identity.LEARNED:
            _LOGGER.info("H3X serial number remembered for the device check")
            self._store_serial(serial)
        elif result == identity.MISMATCH_NEW:
            self._optional_next_read[address] = now + IDENTITY_MISMATCH_RECHECK_S
            _LOGGER.error(
                "Another H3X answers at %s (serial number %s instead of %s). "
                "Nothing is read or written until this is confirmed under "
                "Settings > System > Repairs.",
                self.host, serial, guard.expected,
            )
            self._set_identity_issue(serial)
        elif result == identity.MISMATCH:
            self._optional_next_read[address] = now + IDENTITY_MISMATCH_RECHECK_S
        elif result == identity.CLEARED:
            _LOGGER.warning(
                "The configured H3X answers again at %s; resuming.", self.host
            )
            self._set_identity_issue(None)
        return not guard.writes_blocked

    async def _recheck_identity(self) -> None:
        """While another device is confirmed: re-read only the serial number."""
        address = IDENTITY_BLOCK[0]
        # The check must keep working here, whatever happened to the block.
        self._optional_disabled.discard(address)
        values = await self._read_optional(IDENTITY_BLOCK, decode_identity)
        if values:
            self._check_identity(values.get("serial"))
        else:
            # Not due, or the read failed: never wait longer than the recheck.
            limit = time.monotonic() + IDENTITY_MISMATCH_RECHECK_S
            if self._optional_next_read.get(address, 0) > limit:
                self._optional_next_read[address] = limit

    def accept_replacement(self, serial: str) -> None:
        """The user confirmed a replaced H3X: continue with the new device.

        Entities and history stay. Everything remembered about the old device
        (validation baselines, cached device info) starts again.
        """
        self.identity_guard.accept(serial)
        self._store_serial(serial)
        self._set_identity_issue(None)
        self._validator = TelemetryValidator()
        self._transition_guard = TelemetryTransitionGuard()
        self._last_valid_grid_currents = {}
        self._confirmed_writes.clear()
        self.device_identity = {}
        self._slow_values.clear()
        self._optional_keys.clear()
        self._optional_failures.clear()
        self._optional_disabled.clear()
        self._optional_paused.clear()
        self._optional_next_read.clear()
        self._bms_cell_count = None
        self._bms_module_count = None
        self._cell_parts.clear()
        self._cell_round_open.clear()
        self._cell_part_failed.clear()
        _LOGGER.warning(
            "H3X with serial number %s accepted as the replacement at %s",
            serial, self.host,
        )

    def write_failure_message(self, default: str) -> str:
        """Error text for a failed write: say so when it was never sent."""
        if self._closing:
            return (
                "The H3X integration is being reloaded. The change may not have "
                "been applied; check the value and try again."
            )
        if not self.identity_guard.writes_blocked:
            return default
        return (
            f"Not sent: the device at {self.host} is not confirmed to be the "
            "configured H3X (serial number check). Try again in a few minutes; "
            "if it stays, see Settings > System > Repairs."
        )

    def _write_refused(self, address: int) -> bool:
        """True (and logged) when writes are blocked by the serial number check."""
        if not self.identity_guard.writes_blocked:
            return False
        _LOGGER.error(
            "Write to register %s refused: the device at %s is not confirmed "
            "to be the configured H3X (serial number check).",
            address, self.host,
        )
        return True

    def _next_sequence(self) -> int:
        self._sequence += 1
        return self._sequence

    def _confirm_write(self, address: int, words: list[int]) -> dict:
        """Remember a write right after its read-back, still in the lock."""
        written = written_value(address, words)
        if written is None:
            return {}
        block, key, value = written
        self._confirmed_writes[key] = (self._next_sequence(), block, value)
        return {key: value}

    def _publish_write(self, values: dict) -> None:
        """Show a confirmed write at once, without waiting for the next poll.

        Not async_set_updated_data: that moves the poll timer and would mark a
        failing connection as working.
        """
        if not values or not isinstance(self.data, dict):
            return
        self.data.update(values)
        try:
            self.async_update_listeners()
        except Exception:  # the write itself did succeed
            _LOGGER.exception("Could not update the entities after a write")

    def _merge_confirmed_writes(self, data: dict) -> None:
        """Last step of a poll: a newer confirmed write wins from its reading.

        Once the block has been read after the write, the reading counts again,
        so a change made in the Pylontech app is shown as usual.
        """
        for key, (number, block, value) in list(self._confirmed_writes.items()):
            if self._block_sequence.get(block, 0) > number:
                del self._confirmed_writes[key]
            elif key in data:
                data[key] = value

    def _optional_due(self, block) -> bool:
        """True when a block is on, not switched off, and its interval passed."""
        address = block[0]
        if self._interval(block) <= 0 or address in self._optional_disabled:
            return False
        next_read = self._optional_next_read.get(address)
        return next_read is None or time.monotonic() >= next_read

    async def _read_optional(self, block, decode) -> dict | None:
        """Read an optional block once; never retry or reconnect on a refusal.

        A Modbus exception reply (e.g. illegal address on older firmware) only
        counts a failure; after OPTIONAL_MAX_FAILURES in a row the block is
        disabled until Home Assistant restarts. A timeout or connection error
        closes the connection, exactly like the normal read path, because a
        late reply could otherwise be taken for the answer to the next request,
        and pauses the block for OPTIONAL_PAUSE_S. Either way the block's cached
        values are dropped. Failures never count towards the bad-poll backoff.
        """
        address, count, slave = block
        if self._closing or not self._optional_due(block):
            return None

        self._optional_reads_this_poll += 1
        error = None
        registers = None
        no_answer = False
        started = time.monotonic()
        # Next attempt one interval from now, also after a failure, so a
        # refusing block is not hammered every poll.
        self._optional_next_read[address] = started + self._interval(block)
        async with self._modbus_lock:
            try:
                if not self.client.connected:
                    if not await self._connect():
                        raise ConnectionError("Unable to connect to H3X")
                    self._last_modbus_slave = None
                await self._pace_modbus(slave)
                res = await _modbus_read(self.client, address, count, slave)
                if res is not None and not res.isError():
                    regs = getattr(res, "registers", None)
                    if (
                        isinstance(regs, (list, tuple))
                        and len(regs) == count
                        and all(type(w) is int and 0 <= w <= 0xFFFF for w in regs)
                    ):
                        registers = list(regs)
                        self._block_sequence[address] = self._next_sequence()
                    else:
                        error = "malformed register response"
                else:
                    error = f"Modbus error response: {res}"
            except Exception as err:  # no (valid) answer from the dongle
                self.client.close()
                self._last_modbus_slave = None
                if _task_cancelled():
                    # Shutdown or reload: no failure, no pause, stop at once.
                    raise asyncio.CancelledError from err
                if self._closing:
                    return None
                error = f"{type(err).__name__}: {err}"
                no_answer = True
        duration = time.monotonic() - started

        if registers is not None:
            try:
                values = decode(registers)
            except (struct.error, IndexError, ValueError) as err:
                error = f"decode error: {err}"
            else:
                self._optional_failures[address] = 0
                self._optional_paused.discard(address)
                self._optional_keys[address] = set(values)
                _LOGGER.debug(
                    "Optional read %s/%s (Slave %s): OK in %.2f s",
                    address, count, slave, duration,
                )
                return values

        failures = self._optional_failures.get(address, 0) + 1
        self._optional_failures[address] = failures
        self._optional_paused.discard(address)
        if no_answer:
            self._optional_paused.add(address)
            self._optional_failures[address] = 0
            self._optional_next_read[address] = started + max(
                OPTIONAL_PAUSE_S, self._interval(block)
            )
            outcome = f"; block paused for {OPTIONAL_PAUSE_S // 60} min"
        elif failures >= OPTIONAL_MAX_FAILURES:
            self._optional_disabled.add(address)
            outcome = "; block switched off until Home Assistant restarts"
        else:
            outcome = f"; attempt {failures}/{OPTIONAL_MAX_FAILURES}"
        if no_answer or address in self._optional_disabled:
            # No stale values: the sensors of this block go to unknown.
            for key in self._optional_keys.pop(address, ()):
                self._slow_values.pop(key, None)
        _LOGGER.warning(
            "Optional read %s/%s (Slave %s): FAILED in %.2f s (%s)%s",
            address, count, slave, duration, error, outcome,
        )
        return None

    def _local_now(self) -> datetime:
        """Current time in Home Assistant's time zone (system zone otherwise)."""
        hass = getattr(self, "hass", None)
        zone = getattr(getattr(hass, "config", None), "time_zone", None)
        try:
            return datetime.now(ZoneInfo(zone)) if zone else datetime.now().astimezone()
        except Exception:  # unknown zone name
            return datetime.now().astimezone()

    def _decode_clock(self, regs):
        """PCS 40932-40935: inverter clock (local time) and its drift in s.

        year | month<<8 + day | hour<<8 + minute | second<<8 + weekday.
        Positive drift: the inverter clock is ahead.
        """
        now = self._local_now()
        clock = datetime(
            regs[0], regs[1] >> 8, regs[1] & 0xFF,
            regs[2] >> 8, regs[2] & 0xFF, regs[3] >> 8, tzinfo=now.tzinfo,
        )  # ValueError on an impossible date counts as a failed read
        return {
            "clock_drift": round((clock - now).total_seconds()),
            "inverter_clock": clock.replace(tzinfo=None).isoformat(),
        }

    def _schedule_bms_recheck(self) -> None:
        """Read the daily BMS counters again soon when one needs confirming."""
        if (
            self._validator.awaits_confirmation(SLOW_COUNTERS)
            and self._bms_system_rechecks < BMS_SYSTEM_MAX_RECHECKS
        ):
            self._bms_system_rechecks += 1
            self._optional_next_read[BMS_SYSTEM_BLOCK[0]] = 0
        else:
            self._bms_system_rechecks = 0

    def _drop_cell_values(self, base) -> None:
        """Remove the published values of a cell block (sensors go unknown)."""
        _, keys = self._cell_published.pop(base, (None, ()))
        for key in keys:
            self._slow_values.pop(key, None)

    async def _read_cell_blocks(self) -> None:
        """Read at most one due cell block part in this poll.

        The first part sets the pace: once it is read, the next part is due in
        the next poll, and so on. Each part keeping its own schedule let the
        parts drift apart (a part pushed back by another optional read never
        caught up), until they were too far apart to be combined.

        Published cell values never outlive their data: a failed part, a round
        that cannot be combined, or values older than two intervals make the
        cell sensors unknown.

        A block whose round is half done goes first, so with many parts (7
        modules) the last part of a round is not pushed back by the next one.
        """
        now = time.monotonic()
        order = [
            (BMS_CELL_VOLTAGES_ADDRESS, decode_bms_cell_voltages),
            (BMS_CELL_TEMPERATURES_ADDRESS, decode_bms_cell_temperatures),
        ]
        order.sort(key=lambda item: item[0] not in self._cell_round_open)
        for base, decode in order:
            blocks = self._cell_blocks(base)
            if not blocks:
                continue
            published = self._cell_published.get(base)
            max_age = 2 * self._interval(blocks[0]) + BMS_CELL_PARTS_MAX_AGE_S
            if published and now - published[0] > max_age:
                self._drop_cell_values(base)
            parts = self._cell_parts.setdefault(base, {})
            for index, block in enumerate(blocks):
                if self._optional_reads_this_poll:
                    return
                if not self._optional_due(block):
                    continue
                address = block[0]
                last = index == len(blocks) - 1
                # Each part is checked on its own (implausible value = failure).
                regs = await self._read_optional(
                    block, lambda r: (decode(r), {"_cell_part": list(r)})[1]
                )
                if not regs:
                    # A failed part is never combined with newer parts, and
                    # the cells it covered are no longer known.
                    parts.pop(address - base, None)
                    self._cell_part_failed.add(address)
                    self._drop_cell_values(base)
                    if last:
                        self._cell_round_open.discard(base)
                    continue
                self._cell_part_failed.discard(address)
                parts[address - base] = (time.monotonic(), regs["_cell_part"])
                if not last:
                    self._cell_round_open.add(base)
                    # The next part follows in the next poll, unless it failed
                    # last time (then its own pause or interval applies).
                    following = blocks[index + 1][0]
                    if following not in self._cell_part_failed:
                        self._optional_next_read[following] = 0
                    continue
                self._cell_round_open.discard(base)
                values = self._combine_cell_parts(base, blocks, decode)
                if values:
                    self._slow_values.update(values)
                    self._cell_published[base] = (time.monotonic(), set(values))
                else:
                    self._drop_cell_values(base)

    def build_device_info(self, entry) -> dict:
        """Device registry fields, enriched with firmware data when available.

        A plain dict on purpose: device.device_info() turns it into a
        DeviceInfo for the entities, _push_device_info() passes the fields to
        the device registry as keyword arguments.
        """
        ident = self.device_identity
        info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": entry.title,
            "manufacturer": ident.get("manufacturer") or MANUFACTURER,
            "model": ident.get("model") or MODEL,
        }
        if ident.get("serial"):
            info["serial_number"] = ident["serial"]
        if ident.get("pcs_software_version"):
            info["sw_version"] = f"PCS {ident['pcs_software_version']}"
        bms = [
            f"{label} {ident[key]}"
            for label, key in (("BMS", "bms_main_version"), ("HMI", "bms_hmi_version"))
            if ident.get(key)
        ]
        if bms:
            info["hw_version"] = " / ".join(bms)
        return info

    def _push_device_info(self) -> None:
        """Write firmware/model info to the device registry once it is known.

        At startup this runs before the entities exist (the entities then pick
        it up via build_device_info); if the identity only arrives on a later
        poll, the existing device entry is updated here.
        """
        entry = getattr(self, "config_entry_ref", None)
        if entry is None or not self.device_identity:
            return
        try:
            from homeassistant.helpers import device_registry as dr

            info = self.build_device_info(entry)
            info.pop("name", None)
            dr.async_get(self.hass).async_get_or_create(
                config_entry_id=entry.entry_id, **info
            )
        except Exception as err:  # never let device info break polling
            _LOGGER.debug("Could not update device info: %s", err)

    def _find_suspicious_values(self, data: dict) -> list[str]:
        """Find implausible data or abrupt grid-current changes, without mutating state."""
        suspicious = []

        for key, value in data.items():
            limits = VALUE_RANGES.get(key)
            if limits is None:
                continue

            minimum, maximum = limits

            if (
                not isinstance(value, (int, float))
                or not math.isfinite(value)
                or not minimum <= value <= maximum
            ):
                suspicious.append(key)

        # Detect impossible relationships between individually plausible BMS
        # readings before the stateful validator runs. For example, a cell
        # minimum of 3.27 V cannot exceed a cell maximum of 0.20 V.
        cell_min = data.get("bms_cell_voltage_min")
        cell_max = data.get("bms_cell_voltage_max")
        if (
            isinstance(cell_min, (int, float))
            and isinstance(cell_max, (int, float))
            and math.isfinite(cell_min)
            and math.isfinite(cell_max)
            and cell_min > cell_max
        ):
            for key in ("bms_cell_voltage_min", "bms_cell_voltage_max"):
                if key not in suspicious:
                    suspicious.append(key)

        # Detect isolated current spikes without imposing a universal 40/100 A
        # ceiling: the CT may monitor a much larger installation. A sudden
        # change only *triggers verification*; confirmed high loads are valid.
        for phase in "rst":
            key = f"grid_current_{phase}"
            current = data.get(key)
            if not isinstance(current, (int, float)) or not math.isfinite(current):
                continue
            previous = self._last_valid_grid_currents.get(key)
            if previous is None:
                needs_retry = abs(current) > GRID_CURRENT_INITIAL_RETRY_A
            else:
                needs_retry = abs(current - previous) > GRID_CURRENT_JUMP_RETRY_A
            if needs_retry and key not in suspicious:
                suspicious.append(key)

        # Temporal checks complement broad static ranges (e.g. 35 -> 0 C).
        for key in self._transition_guard.suspicious(data):
            if key not in suspicious:
                suspicious.append(key)
        return suspicious

    async def _read_with_sanity_retry(
        self, address, count, slave, decode, unconfirmed=None, partial_ok=False
    ):
        """Retry a register block once if decoded values look implausible."""
        registers = await self.safe_read(address, count, slave)

        if registers is None:
            return None

        first_values = decode(registers)
        suspicious = self._find_suspicious_values(first_values)
        first_transitions = self._transition_guard.suspicious(first_values)

        if not suspicious:
            return registers

        def log_first_read(level):
            _LOGGER.log(
                level,
                "Suspicious Modbus values at address %s (Slave %s): %s. "
                "Reading register block again on a fresh connection. "
                "Raw registers (first read): %s",
                address, slave, ", ".join(suspicious), list(registers),
            )

        # Evidence/robustness: a suspicious reply may be a late or mixed-up
        # response left on the TCP connection by the dongle. Re-read on a new
        # connection so the second sample cannot share that contamination.
        async with self._modbus_lock:
            self.client.close()
            self._last_modbus_slave = None
        await asyncio.sleep(0.2)

        retry_registers = await self.safe_read(
            address, count, slave
        )

        if retry_registers is None:
            log_first_read(logging.WARNING)
            if unconfirmed is not None:
                for key in first_transitions:
                    if self._transition_guard.should_suppress_unconfirmed(
                        key, first_values[key]
                    ):
                        unconfirmed.add(key)
            if any(key.startswith("grid_current_") for key in suspicious):
                # Without a confirming sample a huge current jump cannot be
                # distinguished from a corrupt Modbus response. Skip this
                # phase block rather than publish an unverified current.
                _LOGGER.warning(
                    "Skipping grid phase block %s: current jump could not be verified",
                    address,
                )
                if partial_ok and unconfirmed is not None:
                    # Combined block: drop only the grid phase values.
                    unconfirmed.update(_GRID_PHASE_KEYS)
                    return registers
                return None
            # The normal validator will reject any static out-of-range values.
            return registers

        changed = [
            (i, a, b)
            for i, (a, b) in enumerate(zip(registers, retry_registers))
            if a != b
        ]
        retry_values = decode(retry_registers)
        still_suspicious = self._find_suspicious_values(retry_values)
        # A confirmed large change may be genuine. If repeat readings differ,
        # suppress ONLY the unconfirmed field, never the whole register block.
        # Temperatures rising rapidly are fail-open to preserve safety signals.
        second_transitions = self._transition_guard.suspicious(retry_values)
        confirmed_changes = set()
        for key in first_transitions | second_transitions:
            if key not in retry_values:
                continue
            if key not in second_transitions:
                continue  # Second reading returned to a plausible value.
            if key in first_transitions and self._transition_guard.confirmed(
                key, first_values[key], retry_values[key]
            ):
                confirmed_changes.add(key)
                continue  # Two consistent samples confirm a real change.
            if unconfirmed is not None and self._transition_guard.should_suppress_unconfirmed(
                key, retry_values[key]
            ):
                unconfirmed.add(key)
                _LOGGER.warning(
                    "Ignoring unconfirmed temporal anomaly %s at %s (Slave %s)",
                    key, address, slave,
                )
        # A confirmed change (e.g. PV MPPT re-sweeping at dusk) is real
        # telemetry, not a fault: report it once at INFO and keep the raw
        # register evidence at DEBUG. Anything else keeps the full WARNINGs.
        if (
            confirmed_changes
            and set(suspicious) <= confirmed_changes
            and second_transitions <= confirmed_changes
        ):
            _LOGGER.info(
                "Confirmed genuine change at address %s (Slave %s): %s",
                address, slave, ", ".join(
                    f"{key} {first_values[key]:g} -> {retry_values[key]:g}"
                    for key in sorted(confirmed_changes)
                ),
            )
            log_first_read(logging.DEBUG)
            _LOGGER.debug(
                "Modbus re-read at address %s (Slave %s) differs in %s of %s "
                "registers (index, first, second): %s",
                address, slave, len(changed), count, changed[:20],
            )
            return retry_registers

        log_first_read(logging.WARNING)
        _LOGGER.warning(
            "Modbus re-read at address %s (Slave %s) differs in %s of %s "
            "registers (index, first, second): %s",
            address, slave, len(changed), count, changed[:20],
        )
        still_suspicious = [
            key for key in still_suspicious if key not in confirmed_changes
        ]

        for key in suspicious:
            if key.startswith("grid_current_") and key in still_suspicious:
                if abs(retry_values[key] - first_values[key]) > GRID_CURRENT_RETRY_AGREEMENT_A:
                    _LOGGER.warning(
                        "Skipping grid phase block %s: unconfirmed current jump "
                        "%s (first=%s A, retry=%s A)",
                        address, key, first_values[key], retry_values[key],
                    )
                    if partial_ok and unconfirmed is not None:
                        unconfirmed.update(_GRID_PHASE_KEYS)
                        continue
                    return None

        if still_suspicious:
            _LOGGER.warning(
                "Modbus retry at address %s (Slave %s) "
                "still contains suspicious values: %s",
                address, slave, ", ".join(still_suspicious),
            )
        else:
            _LOGGER.info(
                "Modbus retry at address %s (Slave %s) "
                "recovered valid telemetry.",
                address, slave,
            )

        return retry_registers
    
    async def safe_read(self, address, count, slave):
        """Read Modbus registers, retrying once after a failed response."""
        registers, _ = await self._read_registers(address, count, slave)
        return registers

    async def _read_registers(self, address, count, slave):
        """Like safe_read, but returns (registers, refused).

        `refused` is True when the H3X did answer, but does not know these
        registers, as opposed to no (usable) answer at all.
        """
        if self._in_poll and self._failed_reads_this_poll >= POLL_MAX_FAILED_READS:
            # The dongle is not answering; do not keep reconnecting this poll.
            return None, False
        async with self._modbus_lock:
            for attempt in range(2):
                if self._closing:
                    return None, False
                refused = False
                try:
                    if not self.client.connected:
                        if not await self._connect():
                            raise ConnectionError("Unable to connect to H3X")
                        self._last_modbus_slave = None

                    # Respect Modbus request pacing and slave switching.
                    await self._pace_modbus(slave)

                    res = await _modbus_read(
                        self.client, address, count, slave
                    )

                    if res is not None and not res.isError():
                        registers = getattr(res, "registers", None)

                        if (
                            isinstance(registers, (list, tuple))
                            and len(registers) == count
                            and all(
                                type(word) is int and 0 <= word <= 0xFFFF
                                for word in registers
                            )
                        ):
                            if attempt == 1:
                                _LOGGER.warning(
                                    "Modbus retry successful at %s (Slave %s)",
                                    address, slave,
                                )
                            self._block_sequence[address] = self._next_sequence()
                            return registers, False

                        error = "Malformed register response"
                    else:
                        error = f"Modbus error response: {res}"
                        refused = _is_refusal(res)

                except (OSError, TimeoutError, ModbusException) as err:
                    if _task_cancelled():
                        # Shutdown or reload: not a dongle error, stop at once.
                        self.client.close()
                        self._last_modbus_slave = None
                        _LOGGER.debug(
                            "Modbus read at %s (Slave %s) cancelled", address, slave
                        )
                        raise asyncio.CancelledError from err
                    error = f"{type(err).__name__}: {err}"

                if self._closing:
                    return None, False
                if attempt == 0:
                    _LOGGER.warning(
                        "Modbus read failed at %s (Slave %s): %s. "
                        "Reconnecting and retrying once.",
                        address, slave, error,
                    )
                    self.client.close()
                    self._last_modbus_slave = None
                    await asyncio.sleep(0.2)
                else:
                    _LOGGER.warning(
                        "Modbus retry failed at %s (Slave %s): %s",
                        address, slave, error,
                    )

            if self._in_poll:
                self._failed_reads_this_poll += 1
            return None, refused


    async def _async_update_data(self):
        """Poll the inverter; back off when the dongle stops answering."""
        self._failed_reads_this_poll = 0
        self._optional_reads_this_poll = 0
        self._in_poll = True
        try:
            if self.identity_guard.mismatch:
                # Another H3X answers: only re-read its serial number now and
                # then, publish nothing, until the user confirms or the
                # configured H3X is back.
                await self._recheck_identity()
                if self.identity_guard.mismatch:
                    raise IdentityMismatch(
                        "Another H3X than the configured one answers; "
                        "confirm it under Settings > System > Repairs."
                    )
            data = await self._async_poll_once()
            if self._closing:
                return self.data or {}
            self._add_period_energy(data)
        except IdentityMismatch:
            raise
        except UpdateFailed:
            if self._closing:  # broken off on purpose: not a failure
                return self.data or {}
            self._register_poll_result(bad=True)
            raise
        finally:
            self._in_poll = False
        self._register_poll_result(
            bad=self._failed_reads_this_poll >= POLL_MAX_FAILED_READS,
            healthy=self._failed_reads_this_poll == 0,
        )
        return data

    def _add_period_energy(self, data: dict) -> None:
        """Energy per day and month; never a reason to lose the poll itself."""
        try:
            changed = self.period_energy.update(
                data, self._local_now(), self.identity_guard.expected,
            )
            if changed and self.save_period_energy is not None:
                self.save_period_energy()
        except Exception:
            _LOGGER.exception("Could not update the energy per day and month")

    def _register_poll_result(self, bad: bool, healthy: bool = False) -> None:
        """Lengthen the poll interval after repeated bad polls; restore on recovery."""
        if bad:
            self._bad_polls += 1
            if (
                self._bad_polls >= BACKOFF_AFTER_BAD_POLLS
                and self.update_interval != timedelta(seconds=BACKOFF_INTERVAL_S)
            ):
                self.update_interval = timedelta(seconds=BACKOFF_INTERVAL_S)
                _LOGGER.warning(
                    "The H3X has not answered for %s polls in a row; polling "
                    "once every %s s until it responds again.",
                    self._bad_polls, BACKOFF_INTERVAL_S,
                )
        elif healthy and (
            self._bad_polls
            or self.update_interval != timedelta(seconds=DEFAULT_SCAN_INTERVAL)
        ):
            self._bad_polls = 0
            # The device was away: check on the next poll that it is still
            # the same H3X (the address may have gone to another device).
            if self.identity_guard.expected is not None:
                self._optional_next_read.pop(IDENTITY_BLOCK[0], None)
            if self.update_interval != timedelta(seconds=DEFAULT_SCAN_INTERVAL):
                self.update_interval = timedelta(seconds=DEFAULT_SCAN_INTERVAL)
                _LOGGER.warning(
                    "The H3X answers again; polling every %s s.",
                    DEFAULT_SCAN_INTERVAL,
                )

    async def _async_poll_once(self):
        """Fetch data from the inverter via Modbus."""
        try:
            data = {}
            unconfirmed = set()
            bms_system_read = False

            r_inverter_main = r_grid_phases = r_inverter_battery = None
            if self.use_single_block_read:
                r_all = await self._read_with_sanity_retry(
                    MAIN_BLOCK_ADDRESS,
                    MAIN_BLOCK_COUNT,
                    2,
                    _decode_single_block_sample,
                    unconfirmed=unconfirmed,
                    partial_ok=True,
                )
                if r_all:
                    self._single_block_failures = 0
                    r_inverter_main = r_all[MAIN_SLICE]
                    r_inverter_battery = r_all[BATTERY_SLICE]
                    r_grid_phases = r_all[GRID_PHASE_SLICE]
                else:
                    self._single_block_failures += 1
                    if self._single_block_failures >= SINGLE_BLOCK_MAX_FAILURES:
                        self.use_single_block_read = False
                        _LOGGER.warning(
                            "Combined Modbus read of %s-%s failed %s times in a "
                            "row; using the three smaller reads instead.",
                            MAIN_BLOCK_ADDRESS,
                            MAIN_BLOCK_ADDRESS + MAIN_BLOCK_COUNT - 1,
                            self._single_block_failures,
                        )
                    else:
                        _LOGGER.warning(
                            "Combined Modbus read failed (%s/%s); using the "
                            "smaller reads for this poll.",
                            self._single_block_failures,
                            SINGLE_BLOCK_MAX_FAILURES,
                        )

            if not self.use_single_block_read or r_inverter_main is None:
                r_inverter_main = await self._read_with_sanity_retry(
                    30100, 48, 2, _decode_main_sample, unconfirmed=unconfirmed,
                )
                r_grid_phases = await self._read_with_sanity_retry(
                    30183, 9, 2, _decode_grid_phase_sample, unconfirmed=unconfirmed,
                )
                r_inverter_battery = await self._read_with_sanity_retry(
                    30156, 30, 2, _decode_battery_sample, unconfirmed=unconfirmed,
                )

            if r_inverter_main:
                data["ac_total_power"] = get_32bit_int(r_inverter_main, 0)
                data["grid_total_power"] = get_32bit_int(r_inverter_main, 8)
                data["inverter_status"] = get_16bit_uint(r_inverter_main, 15)

                data["pv1_voltage"] = get_16bit_uint(r_inverter_main, 19) * 0.1
                data["pv1_current"] = get_16bit_uint(r_inverter_main, 20) * 0.1
                data["pv2_voltage"] = get_16bit_uint(r_inverter_main, 21) * 0.1
                data["pv2_current"] = get_16bit_uint(r_inverter_main, 22) * 0.1
                data["pv3_voltage"] = get_16bit_uint(r_inverter_main, 23) * 0.1
                data["pv3_current"] = get_16bit_uint(r_inverter_main, 24) * 0.1

                data["pv_total_power"] = get_32bit_int(r_inverter_main, 27)
                data["pv_total_energy"] = get_32bit_float(r_inverter_main, 29)
                data["grid_voltage_r"] = get_16bit_uint(r_inverter_main, 31) * 0.1
                data["ac_current_r"] = get_16bit_uint(r_inverter_main, 32) * 0.1
                data["grid_voltage_s"] = get_16bit_uint(r_inverter_main, 33) * 0.1
                data["ac_current_s"] = get_16bit_uint(r_inverter_main, 34) * 0.1
                data["grid_voltage_t"] = get_16bit_uint(r_inverter_main, 35) * 0.1
                data["ac_current_t"] = get_16bit_uint(r_inverter_main, 36) * 0.1
                data["ac_frequency"] = get_16bit_uint(r_inverter_main, 40) * 0.01
                data["inverter_temperature"] = get_16bit_int(r_inverter_main, 46) * 0.1
                data["heatsink_temperature"] = get_16bit_int(r_inverter_main, 47) * 0.1

                # Already inside the existing 30100/48 read: no extra Modbus traffic.
                # 30110/30112: third-party meter (CT2 / AC-coupled PV). The V1.2
                # protocol says U32; the official integration reads it signed.
                data["third_party_meter_power"] = get_32bit_int(r_inverter_main, 10)
                data["third_party_meter_energy"] = get_32bit_float(r_inverter_main, 12)
                data["fault_code"] = get_16bit_uint(r_inverter_main, 17)
                data["warning_code"] = get_16bit_uint(r_inverter_main, 18)
                # 30142 ISO: insulation resistance PV/DC to earth, kOhm (U16).
                data["isolation_resistance"] = get_16bit_uint(r_inverter_main, 42)
                # 30141/30143-30145, same block: DC bus voltage, DC injection
                # and leakage current (mA, signed), N-PE voltage (0.1 V, signed).
                data["dc_bus_voltage"] = get_16bit_uint(r_inverter_main, 41) * 0.1
                data["dc_injection_current"] = get_16bit_int(r_inverter_main, 43)
                data["leakage_current"] = get_16bit_int(r_inverter_main, 44)
                data["n_pe_voltage"] = get_16bit_int(r_inverter_main, 45) * 0.1

            # Per-phase grid current/power (CT clamp measurements at the grid connection).
            if r_grid_phases:
                data["grid_current_r"] = get_16bit_int(r_grid_phases, 0) * 0.1
                data["grid_current_s"] = get_16bit_int(r_grid_phases, 1) * 0.1
                data["grid_current_t"] = get_16bit_int(r_grid_phases, 2) * 0.1
                data["grid_power_r"] = get_32bit_int(r_grid_phases, 3)
                data["grid_power_s"] = get_32bit_int(r_grid_phases, 5)
                data["grid_power_t"] = get_32bit_int(r_grid_phases, 7)

            if r_inverter_battery:
                data["total_grid_import"] = get_32bit_float(r_inverter_battery, 0)
                data["total_grid_export"] = get_32bit_float(r_inverter_battery, 2)

                # 30160 AC Output Substate: 0 null, 1 grid-tied, 2 backup.
                data["grid_mode"] = get_16bit_uint(r_inverter_battery, 4)
                raw_status = get_16bit_uint(r_inverter_battery, 5)
                data["battery_status"] = BATTERY_STATUS_MAP.get(raw_status, f"Unknown ({raw_status})")
                data["battery_power"] = get_32bit_int(r_inverter_battery, 6)
                data["battery_voltage"] = get_16bit_uint(r_inverter_battery, 8) * 0.1
                data["battery_current"] = get_16bit_int(r_inverter_battery, 9) * 0.1
                data["eps_voltage"] = get_16bit_uint(r_inverter_battery, 14) * 0.1   # 30170
                data["eps_frequency"] = get_16bit_uint(r_inverter_battery, 15) * 0.01  # 30171
                data["eps_power"] = get_32bit_int(r_inverter_battery, 16)              # 30172
                data["eps_output_energy"] = get_32bit_float(r_inverter_battery, 24)    # 30180
                data["total_battery_charge"] = get_32bit_float(r_inverter_battery, 18)
                data["total_battery_discharge"] = get_32bit_float(r_inverter_battery, 20)
                data["battery_soc"] = get_16bit_uint(r_inverter_battery, 26)
                # 30166-30168, same block. Bit meanings are not documented:
                # published as raw masks, the binary sensors only show "not 0".
                data["charge_forbidden_mask"] = get_16bit_uint(r_inverter_battery, 10)
                data["discharge_forbidden_mask"] = get_16bit_uint(r_inverter_battery, 11)
                data["forced_charge_request"] = get_16bit_uint(r_inverter_battery, 12)

            # Keep independent control ranges separate from telemetry blocks.
            r_active = await self.safe_read(40400, 3, 2)
            if r_active:
                data["active_power_control_mode"] = get_16bit_uint(r_active, 0)
                data["meter_export_power_max"] = get_32bit_int(r_active, 1)

            r_hp = await self.safe_read(40848, 1, 2)
            if r_hp:
                data["heat_pump"] = get_16bit_uint(r_hp, 0)

            r_ems = await self._read_with_sanity_retry(
                40901,
                26,
                2,
                lambda regs: {
                    "charge_discharge_power": get_16bit_int(regs, 0),
                    "charge_limit_soc": get_16bit_uint(regs, 1),
                    "discharge_limit_soc": get_16bit_uint(regs, 2),
                    "period_1": get_16bit_uint(regs, 7),
                    "period_2": get_16bit_uint(regs, 13),
                    "period_3": get_16bit_uint(regs, 19),
                    "period_4": get_16bit_uint(regs, 25),
                },
                unconfirmed=unconfirmed,
            )
            if r_ems:
                data["charge_discharge_power"] = get_16bit_int(r_ems, 0)
                data["charge_limit_soc"] = get_16bit_uint(r_ems, 1)
                data["discharge_limit_soc"] = get_16bit_uint(r_ems, 2)
                data["eps_enable"] = get_16bit_uint(r_ems, 3)                          # 40904
                data["ems_mode"] = str(get_16bit_uint(r_ems, 6))
                data["period_1"] = get_16bit_uint(r_ems, 7)
                data["period_2"] = get_16bit_uint(r_ems, 13)
                data["period_3"] = get_16bit_uint(r_ems, 19)
                data["period_4"] = get_16bit_uint(r_ems, 25)

            # Optional PCS (slave 2) reads, still before switching to slave 1.
            # Skipped entirely when a normal read already failed this poll, so a
            # struggling dongle never gets extra requests.
            # Each block is read only when its own interval has passed.
            if self._failed_reads_this_poll == 0:
                identity_changed = False
                for block, decode in (
                    (IDENTITY_BLOCK, decode_identity),
                    (DEVICE_INFO_EXT_BLOCK, decode_device_info_ext),
                ):
                    values = await self._read_optional(block, decode)
                    if values:
                        if block is IDENTITY_BLOCK and not self._check_identity(
                            values.get("serial")
                        ):
                            # Not (yet) the configured H3X: keep its details
                            # out of the device registry.
                            continue
                        self.device_identity.update(values)
                        identity_changed = True
                if identity_changed:
                    self._push_device_info()
                for block, decode in (
                    (FAULT_BITS_BLOCK, decode_fault_bits),
                    (MONITOR_EXT_BLOCK, decode_monitor_ext),
                    (SITE_LIMIT_BLOCK, decode_site_limit),
                    (SCHEDULE_BLOCK, decode_schedules),
                    (EXCEPTION_CODES_BLOCK, decode_exception_codes),
                    (CLOCK_BLOCK, self._decode_clock),
                    *((b, decode_grid_profile(b)) for b in GRID_PROFILE_BLOCKS),
                ):
                    values = await self._read_optional(block, decode)
                    if values:
                        self._slow_values.update(values)

            # Read all BMS values from one contiguous slave-1 block.
            r_bms = await self._read_with_sanity_retry(
                5123,
                30,
                1,
                lambda regs: {
                    "bms_voltage": get_16bit_uint(regs, 0) * 0.1,
                    "bms_temperature": get_16bit_int(regs, 3) * 0.1,
                    "bms_soc": get_16bit_uint(regs, 4),
                    "bms_cell_voltage_max": get_16bit_uint(regs, 13) * 0.001,
                    "bms_cell_voltage_min": get_16bit_uint(regs, 14) * 0.001,
                    "bms_soh": get_16bit_uint(regs, 29),
                },
                unconfirmed=unconfirmed,
            )
            if r_bms:
                data["bms_voltage"] = get_16bit_uint(r_bms, 0) * 0.1
                data["bms_temperature"] = get_16bit_int(r_bms, 3) * 0.1
                data["bms_soc"] = get_16bit_uint(r_bms, 4)
                data["bms_cycles"] = get_16bit_uint(r_bms, 5)
                data["bms_cell_voltage_max"] = get_16bit_uint(r_bms, 13) * 0.001
                data["bms_cell_voltage_min"] = get_16bit_uint(r_bms, 14) * 0.001
                data["bms_soh"] = get_16bit_uint(r_bms, 29)

            # Optional BMS (slave 1) device info, after the normal BMS read so
            # the slave only switches once per poll.
            if self._failed_reads_this_poll == 0:
                values = await self._read_optional(
                    BMS_DEVICE_INFO_BLOCK, decode_bms_device_info
                )
                if values:
                    self.device_identity.update(values)
                    self._push_device_info()
                values = await self._read_optional(BMS_SYSTEM_BLOCK, decode_bms_system)
                if values:
                    bms_system_read = True
                    self._slow_values.update(values)
                    count = values.get("bms_cell_count")
                    if isinstance(count, int) and count > 0:
                        if count != self._bms_cell_count:
                            self._cell_parts.clear()  # module added/removed
                            for base in list(self._cell_published):
                                self._drop_cell_values(base)
                            self._cell_round_open.clear()
                            self._cell_part_failed.clear()
                        self._bms_cell_count = count
                    modules = values.get("bms_module_count")
                    if isinstance(modules, int) and modules > 0:
                        self._bms_module_count = modules

                # Individual cells: only when 0x1100 is read (cell count), and
                # never in a poll that already made another optional read. A
                # large battery is read in parts, one part per poll; the values
                # are published once all parts of a block are in.
                if self.bms_system_enabled:
                    await self._read_cell_blocks()

            # Slow optional values are cached between their reads, so their
            # sensors do not flip to unknown in between. Only added when this
            # poll produced real data, so a dead dongle still raises UpdateFailed.
            if data:
                data = {**self._slow_values, **data}

            # Drop just the unconfirmed fields; preserve all other readings.
            for key in unconfirmed:
                data.pop(key, None)
            # Validate before exposing values or deriving any power sensors.
            self._validator.phase_count = TelemetryValidator.phase_count_from_model(
                self.device_identity.get("model")
            )
            data = self._validator.validate(
                data, repeated=() if bms_system_read else SLOW_COUNTERS
            )
            if bms_system_read:
                self._schedule_bms_recheck()
            if not data:
                raise UpdateFailed("No data received out of inverter.")
            # Update the comparison baseline only from values accepted by the
            # existing stateful validator, never from rejected raw samples.
            for phase in "rst":
                key = f"grid_current_{phase}"
                if key in data:
                    self._last_valid_grid_currents[key] = data[key]

            # Baselines must never be updated with rejected/unconfirmed values.
            self._transition_guard.remember(data)
            self._merge_confirmed_writes(data)
            return data

        except UpdateFailed:
            raise
        except ModbusException as err:
            raise UpdateFailed(f"error with modbus communication: {err}")
        except Exception as err:
            raise UpdateFailed(f"unexpected error: {err}")

    async def _verify_write_locked(
        self, address: int, expected: list[int], slave: int
    ) -> bool:
        """Verify written registers while holding the Modbus lock."""
        try:
            await self._pace_modbus(slave)

            response = await _modbus_read(
                self.client, address, len(expected), slave
            )

            if response is None or response.isError():
                _LOGGER.error(
                    "Modbus write verification read failed at %s "
                    "(Slave %s): %s",
                    address, slave, response,
                )
                return False

            actual = getattr(response, "registers", None)

            if (
                not isinstance(actual, (list, tuple))
                or list(actual) != expected
            ):
                _LOGGER.error(
                    "Modbus write verification mismatch at %s "
                    "(Slave %s): expected %s, received %s",
                    address, slave, expected, actual,
                )
                return False

            # Only report success after the read-back matches exactly. This
            # does not imply the device has already physically acted on it.
            if len(expected) == 1:
                _LOGGER.info(
                    "Modbus write verified at %s (Slave %s): value %s",
                    address, slave, actual[0],
                )
            else:
                _LOGGER.info(
                    "Modbus write verified at %s (Slave %s): values %s",
                    address, slave, list(actual),
                )
            return True

        except (OSError, TimeoutError, ModbusException) as err:
            _LOGGER.error(
                "Modbus write verification error at %s "
                "(Slave %s): %s",
                address, slave, err,
            )
            # The caller will reconnect and check the register again. Avoid
            # closing the connection twice before that recovery step.
            return False

    async def _reconcile_write_locked(
        self, address: int, expected: list[int], slave: int
    ) -> bool:
        """After an unconfirmed write, reconnect and READ; never repeat the write.

        The write might have reached the inverter even if its acknowledgement was
        lost. A matching read-back confirms the *requested register state*, not
        that a write took place (it may already have held that value).
        """
        # The caller already owns _modbus_lock. Never call safe_read here;
        # re-acquiring the same lock would deadlock.
        self.client.close()
        self._last_modbus_slave = None
        await asyncio.sleep(0.2)
        try:
            if not await self._connect():
                raise ConnectionError("Unable to reconnect for write verification")
            await self._pace_modbus(slave)
            response = await _modbus_read(
                self.client, address, len(expected), slave
            )
            if response is None or response.isError():
                _LOGGER.error(
                    "Modbus write outcome unknown at %s (Slave %s): "
                    "reconnect read returned %s; write NOT repeated",
                    address, slave, response,
                )
                return False
            actual = getattr(response, "registers", None)
            if not isinstance(actual, (list, tuple)) or (
                len(actual) != len(expected)
                or not all(type(word) is int and 0 <= word <= 0xFFFF for word in actual)
            ):
                _LOGGER.error(
                    "Modbus write outcome unknown at %s (Slave %s): "
                    "invalid reconnect read %s; write NOT repeated",
                    address, slave, actual,
                )
                return False
            if list(actual) != expected:
                _LOGGER.error(
                    "Modbus write requested state NOT confirmed at %s (Slave %s): "
                    "expected %s, read %s; write NOT repeated",
                    address, slave, expected, list(actual),
                )
                return False
            _LOGGER.warning(
                "Modbus write acknowledgement/verification was uncertain at %s "
                "(Slave %s), but requested register state confirmed by reconnect "
                "read-back: %s; write NOT repeated",
                address, slave, list(actual),
            )
            return True
        except (OSError, TimeoutError, ModbusException) as err:
            _LOGGER.error(
                "Modbus write outcome unknown at %s (Slave %s): "
                "reconnect read failed: %s; write NOT repeated",
                address, slave, err,
            )
            self.client.close()
            self._last_modbus_slave = None
            return False

    async def _run_write(self, write) -> bool:
        """Run a write to the end, even when the caller is cancelled.

        An automation in mode: restart, or a service call whose connection
        drops, cancels the task that called us. Without this, that cancel
        would break off the Modbus transaction halfway (pymodbus then reports
        "Request cancelled outside library") or the coordinator refresh that
        follows a write, which Home Assistant then silently counts as a failed
        update: the entities stay unavailable to service calls until the next
        poll. The write runs in its own task and is shielded from the caller;
        the caller still sees its own cancellation.
        """
        task = asyncio.ensure_future(write)
        self._write_tasks.add(task)
        task.add_done_callback(self._write_tasks.discard)
        return await asyncio.shield(task)

    async def async_write_register(self, address: int, value: int, slave: int = 2) -> bool:
        """Write a signed or unsigned 16-bit value to a Modbus register."""
        if self._closing:
            return False
        return await self._run_write(self._write_register(address, value, slave))

    async def async_write_register_32bit(self, address: int, value: int, slave: int = 2) -> bool:
        """Write a 32-bit signed value as two consecutive registers."""
        if self._closing:
            return False
        return await self._run_write(self._write_register_32bit(address, value, slave))

    async def async_write_schedule(self, number: int, field: str, value) -> str | None:
        """Change one field of a charge/discharge schedule.

        Returns None when the H3X confirmed it, otherwise the error text for
        the user. The change is refused when it would make two schedules that
        are switched on overlap.
        """
        if self._closing:
            return self.write_failure_message("Not sent.")
        return await self._run_write(self._write_schedule(number, field, value))

    async def _write_schedule(self, number: int, field: str, value) -> str | None:
        """Read all schedules, check the change, write one register."""
        address = schedule_register(number, field)
        if self._write_refused(address):
            return self.write_failure_message("Not sent.")
        async with self._schedule_lock:
            # Never decide on cached values: the app may have changed them, and
            # a weekday is one bit in a register shared by all seven days.
            regs, unsupported = None, True
            if SCHEDULE_BLOCK[0] not in self._optional_disabled:
                regs, unsupported = await self._read_registers(*SCHEDULE_FULL_BLOCK)
            index = address - SCHEDULE_FULL_BLOCK[0]
            if regs is None:
                if field != "enabled":
                    return (
                        f"Not sent: the current content of the schedules could "
                        f"not be read (period {number}). Try again in a moment."
                    )
                if value and not unsupported:
                    return (
                        f"Not sent: the schedules could not be read, so period {number} "
                        "could not be checked for overlap with the other "
                        "schedules. Try again in a moment."
                    )
                # Switching off is always safe. On firmware that does not know
                # these registers, switching on worked before the check
                # existed, so it keeps working without it.
                if value:
                    _LOGGER.warning(
                        "This firmware does not show the content of the "
                        "schedules; switching period %s on without checking "
                        "for overlap", number,
                    )
                raw = encode_field(field, value, 0)
            else:
                raw = encode_field(field, value, regs[index])
                changed = list(regs)
                changed[index] = raw
                # Mode and power cannot create an overlap, so an overlap that
                # was made in the app does not block changing those.
                conflict = None
                if field not in ("mode", "power"):
                    conflict = schedule_conflict(changed, number)
                if conflict:
                    return (
                        f"Not sent: {conflict}. Switch one of them off first, "
                        "or change its times or weekdays."
                    )
            # Let the refresh after the write read the content again, also when
            # the result is uncertain or a running poll just read the block.
            self._optional_next_read[SCHEDULE_BLOCK[0]] = 0
            written = await self._write_register(address, raw, SCHEDULE_FULL_BLOCK[2])
            self._optional_next_read[SCHEDULE_BLOCK[0]] = 0
            if not written:
                return self.write_failure_message(
                    f"The H3X did not confirm the change of period {number} "
                    f"(register {address}). It may not have been applied; see "
                    "the Home Assistant log."
                )
            return None

    async def _write_register(self, address: int, value: int, slave: int = 2) -> bool:
        """Write a signed or unsigned 16-bit value to a Modbus register."""
        if self._write_refused(address):
            return False
        try:
            if value < 0:
                value &= 0xFFFF

            async with self._modbus_lock:
                # Again, now that it is this write's turn: a poll may have read
                # another serial number while it was waiting.
                if self._write_refused(address):
                    return False
                if not self.client.connected:
                    if not await self._connect():
                        raise ConnectionError("Unable to connect to H3X")
                    self._last_modbus_slave = None

                await self._pace_modbus(slave)
                
                # A timeout during a write does NOT prove it was rejected.
                # Inspect the register after reconnect, never blindly re-write.
                try:
                    try:
                        res = await self.client.write_register(
                            address=address, value=value, slave=slave
                        )
                    except TypeError:
                        try:
                            res = await self.client.write_register(
                                address=address, value=value, unit=slave
                            )
                        except TypeError:
                            res = await self.client.write_register(
                                address=address, value=value, device_id=slave
                            )
                    acknowledged = res is not None and not res.isError()
                except (OSError, TimeoutError, ModbusException) as err:
                    acknowledged = False
                    _LOGGER.warning(
                        "Modbus write response uncertain at %s (Slave %s): %s; "
                        "checking requested register state after reconnect",
                        address, slave, err,
                    )
                else:
                    if not acknowledged:
                        _LOGGER.warning(
                            "Modbus write not acknowledged at %s (Slave %s): %s; "
                            "checking requested register state after reconnect",
                            address, slave, res,
                        )

                verified = (
                    await self._verify_write_locked(address, [value], slave)
                    if acknowledged else False
                )
                if not verified:
                    verified = await self._reconcile_write_locked(
                        address, [value], slave
                    )
                written = self._confirm_write(address, [value]) if verified else {}
            self._publish_write(written)

            # A refresh failure must not change a verified write result.
            try:
                await self.async_request_refresh()
            except Exception as err:
                _LOGGER.warning(
                    "Modbus write verification result %s at %s (Slave %s), "
                    "but coordinator refresh failed: %s",
                    verified, address, slave, err,
                )
            return verified

        except Exception as err:
            _LOGGER.error(
                "Error writing register %s (Slave %s): %s",
                address, slave, err,
            )
            return False

        

    async def _write_register_32bit(self, address: int, value: int, slave: int = 2) -> bool:
        """Write a 32-bit signed value as two consecutive registers."""
        if self._write_refused(address):
            return False
        try:
            # Split into two big-endian 16-bit registers.
            packed = struct.pack(">i", value)
            high, low = struct.unpack(">HH", packed)

            async with self._modbus_lock:
                # Again, now that it is this write's turn: a poll may have read
                # another serial number while it was waiting.
                if self._write_refused(address):
                    return False
                if not self.client.connected:
                    if not await self._connect():
                        raise ConnectionError("Unable to connect to H3X")
                    self._last_modbus_slave = None

                await self._pace_modbus(slave) 

                try:
                    try:
                        res = await self.client.write_registers(
                            address=address, values=[high, low], slave=slave,
                        )
                    except TypeError:
                        try:
                            res = await self.client.write_registers(
                                address=address, values=[high, low], unit=slave,
                            )
                        except TypeError:
                            res = await self.client.write_registers(
                                address=address, values=[high, low], device_id=slave,
                            )
                    acknowledged = res is not None and not res.isError()
                except (OSError, TimeoutError, ModbusException) as err:
                    acknowledged = False
                    _LOGGER.warning(
                        "Modbus 32-bit write response uncertain at %s (Slave %s): "
                        "%s; checking requested register state after reconnect",
                        address, slave, err,
                    )
                else:
                    if not acknowledged:
                        _LOGGER.warning(
                            "Modbus 32-bit write not acknowledged at %s (Slave %s): "
                            "%s; checking requested register state after reconnect",
                            address, slave, res,
                        )

                verified = (
                    await self._verify_write_locked(address, [high, low], slave)
                    if acknowledged else False
                )
                if not verified:
                    verified = await self._reconcile_write_locked(
                        address, [high, low], slave
                    )
                written = (
                    self._confirm_write(address, [high, low]) if verified else {}
                )
            self._publish_write(written)

            # A refresh failure must not change a verified write result.
            try:
                await self.async_request_refresh()
            except Exception as err:
                _LOGGER.warning(
                    "Modbus write verification result %s at %s (Slave %s), "
                    "but coordinator refresh failed: %s",
                    verified, address, slave, err,
                )
            return verified

        except Exception as err:
            _LOGGER.error(
                "Error writing 32-bit register %s (Slave %s): %s",
                address, slave, err,
            )
            return False

