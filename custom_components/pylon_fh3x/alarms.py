"""Decode Force H3X PCS fault and warning bit fields.

The bit tables are taken from the official Pylontech Research integration
(https://github.com/Pylontech-Research/HA-pylontech-force-H3X,
custom_components/pylontech_fh3x/alarm_history.py), MIT License,
Copyright (c) 2026 FH3X Energy Card contributors.

Bits 0-31 come from registers 30148-30151 (fault/warning bits), bits 32 and
up from the extended words at 30626-30629.
"""
from __future__ import annotations

PCS_FAULTS = {
    0: "MCU fault",
    1: "Current sensor fault",
    2: "GFCI device fault",
    3: "Relay fault",
    4: "PV voltage high",
    5: "Isolation fault",
    6: "GFCI fault",
    7: "Overtemperature",
    8: "Grid missing",
    9: "Grid overvoltage",
    10: "Grid overfrequency",
    11: "DC injection current high",
    12: "Flash fault",
    13: "Main/voice MCU communication fault",
    14: "Bus voltage high",
    15: "Bus voltage low",
    16: "DRM S9 fault",
    17: "DRM S0 fault",
    18: "PE connection missing",
    19: "Bus voltage imbalance",
    20: "BMS communication failure",
    21: "CT not connected",
    22: "CT reverse connection",
    23: "Battery not connected",
    24: "Backup load overvoltage",
    25: "DC arc fault",
    26: "AFCI self-test fault",
    27: "Parallel address assignment fault",
    28: "Battery precharge circuit fault",
    29: "Battery protection GPIO fault",
    30: "Shutdown circuit fault",
    31: "Battery relay fault",
    32: "Meter communication fault",
    34: "Parallel slave CAN communication loss",
    35: "Parallel slave received master fault",
    36: "Parallel slave synchronization loss",
    39: "Parallel software version mismatch",
    40: "Battery voltage exceeds limit",
    42: "Parallel grid phase-order mismatch",
    43: "EPS voltage exceeds limit",
    44: "Grid phase fault",
}

PCS_WARNINGS = {
    0: "PV1 overcurrent",
    1: "PV2 overcurrent",
    2: "PV3 overcurrent",
    4: "PV1 undervoltage",
    5: "PV2 undervoltage",
    6: "PV3 undervoltage",
    8: "Bus overvoltage",
    9: "Bus undervoltage",
    10: "Inverter overcurrent",
    11: "Anti-islanding protection",
    12: "Grid peak overvoltage",
    13: "Firmware update active",
    14: "PE connection missing",
    15: "Grid voltage consistency warning",
    16: "Fan abnormal",
    17: "Backup load overload",
    18: "SPD failure",
    28: "Battery overcurrent",
    35: "First grid-connection parameters error",
    37: "Bus boost anomaly",
    38: "EPS instantaneous overcurrent",
}

# HA state strings are limited to 255 characters.
MAX_STATE_LENGTH = 250


def active_issues(bits: int, names: dict[int, str]) -> list[str]:
    """Return readable names for every set bit, including unknown bits."""
    issues = []
    bit = 0
    while bits >> bit:
        if bits & (1 << bit):
            issues.append(names.get(bit, f"Unknown bit {bit}"))
        bit += 1
    return issues


def combined_bits(data: dict, base_key: str) -> int | None:
    """Combine the base (bits 0-31) and extended (bits 32+) words.

    Returns None when the base word is not available. The extended word is
    optional: firmware that does not answer 30626 still yields bits 0-31.
    """
    base = data.get(base_key)
    if not isinstance(base, int):
        return None
    extended = data.get(f"{base_key}_extended")
    if isinstance(extended, int):
        return base | (extended << 32)
    return base


def issues_state(issues: list[str]) -> str:
    """Short state text: "None" or the joined issue names."""
    if not issues:
        return "None"
    text = ", ".join(issues)
    if len(text) > MAX_STATE_LENGTH:
        text = text[: MAX_STATE_LENGTH - 3] + "..."
    return text


# PCS 30152 Firmware Update State (Modbus protocol V1.2).
FIRMWARE_UPDATE_STATE_MAP = {
    0: "Idle",
    1: "Download finished",
    2: "Update finished",
}

# PCS 30160 AC Output Substate (Modbus protocol V1.2).
GRID_MODE_MAP = {
    0: "Null",
    1: "Grid-tied",
    2: "Backup",
}


# Exception codes (30872-30881): our own short names for the codes seen in
# the field and the common ones; anything else is shown as its number.
EXCEPTION_CODE_NAMES = {
    1: "MCU", 2: "IPC", 3: "inverter current (hardware)",
    5: "bus voltage (hardware)", 6: "inverter current high", 8: "grid missing",
    9: "grid voltage peak", 10: "grid voltage", 11: "grid frequency",
    13: "grid 10-min mean voltage", 15: "bus voltage high", 16: "bus voltage low",
    18: "islanding", 20: "temperature high", 21: "DC injection",
    22: "NVM error", 23: "current sensor", 29: "relay", 37: "temperature low",
    39: "low voltage ride-through", 40: "shutdown", 42: "bus unbalance",
    45: "off-grid current peak", 46: "off-grid current high",
    47: "switch on-grid to off-grid", 48: "switch off-grid to on-grid",
    51: "battery SOC low", 52: "EPS overload", 53: "remote shutdown",
    55: "first grid connection parameters",
    101: "slave MCU", 102: "slave IPC", 104: "slave bus voltage (hardware)",
    106: "slave battery current (hardware)", 110: "slave battery current high",
    111: "slave battery voltage high", 112: "slave battery voltage low",
    113: "slave bus voltage high", 114: "slave bus voltage low",
    115: "slave leakage current", 116: "slave current sensor",
    118: "slave leakage current device", 119: "slave bus voltage rise",
    120: "slave insulation", 128: "slave fan", 130: "slave shutdown",
    133: "slave CAN communication", 134: "slave chip", 135: "slave precharge relay",
    136: "slave battery relay", 137: "slave battery shutdown",
    139: "slave battery protection", 141: "slave precharge circuit",
    142: "slave parallel address", 145: "slave BMS soft reset",
}
