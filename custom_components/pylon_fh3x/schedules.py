"""Charge/discharge schedules: register layout, values and overlap check.

Four schedules of six registers each, 40908-40931. Layout per schedule (from
the Pylontech Research integration, MIT, and checked against a live H3X):
on/off, start, end, mode (0 charge, 1 discharge), power (0.1 %), weekday mask.
"""
from __future__ import annotations

SCHEDULE_NUMBERS = (1, 2, 3, 4)
# All schedules, on/off registers included; read fresh before each change.
SCHEDULE_FULL_BLOCK = (40908, 24, 2)
SCHEDULE_REGISTERS = 6

# Offset of each field within a schedule. Weekdays are bits of one register.
FIELD_OFFSETS = {
    "enabled": 0, "start": 1, "end": 2, "mode": 3, "power": 4, "weekdays": 5,
}
MODES = {0: "charge", 1: "discharge"}
MODES_REVERSE = {name: raw for raw, name in MODES.items()}

# Weekday bits of a schedule: bit 0 = Sunday ... bit 6 = Saturday.
SCHEDULE_WEEKDAY_BITS = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
SCHEDULE_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

MINUTES_PER_DAY = 24 * 60
MINUTES_PER_WEEK = 7 * MINUTES_PER_DAY


def schedule_register(number: int, field: str) -> int:
    """Register address of one field of one schedule."""
    return (
        SCHEDULE_FULL_BLOCK[0]
        + (number - 1) * SCHEDULE_REGISTERS
        + FIELD_OFFSETS[field]
    )


def _clock(register: int) -> str | None:
    """HH:MM from a schedule time register (hour in the high byte), or None."""
    hour, minute = register >> 8, register & 0xFF
    return f"{hour:02d}:{minute:02d}" if hour < 24 and minute < 60 else None


def _decode_content(number: int, regs) -> dict:
    """Start, end, mode, power and weekdays from five registers."""
    start, end, mode, power, days = regs
    return {
        f"period_{number}_start": _clock(start),
        f"period_{number}_end": _clock(end),
        f"period_{number}_mode": MODES.get(mode),
        f"period_{number}_power": round(power * 0.1, 1) if power <= 1000 else None,
        f"period_{number}_weekdays": (
            [day for day in SCHEDULE_WEEKDAYS
             if days & (1 << SCHEDULE_WEEKDAY_BITS.index(day))]
            if days <= 0x7F else None
        ),
    }


def decode_schedules(regs) -> dict:
    """PCS 40909-40931: content of the four charge/discharge schedules.

    Starts at the start time of schedule 1; the on/off registers of schedules
    2-4 lie in between and are skipped (they come every 5 s with 40901).
    A field with an impossible raw value is None instead of a made-up value.
    """
    values = {}
    for number in SCHEDULE_NUMBERS:
        base = (number - 1) * SCHEDULE_REGISTERS
        values.update(_decode_content(number, regs[base:base + 5]))
    return values


def decode_register(address: int, word: int) -> tuple[str, str, object] | None:
    """(field, key, value) of one schedule register, None for another one."""
    offset = address - SCHEDULE_FULL_BLOCK[0]
    if not 0 <= offset < SCHEDULE_FULL_BLOCK[1]:
        return None
    number = offset // SCHEDULE_REGISTERS + 1
    position = offset % SCHEDULE_REGISTERS
    field = next(name for name, at in FIELD_OFFSETS.items() if at == position)
    if field == "enabled":
        return field, f"period_{number}", word
    content = [0] * 5
    content[position - 1] = word
    key = f"period_{number}_{field}"
    return field, key, _decode_content(number, content)[key]


def encode_field(field: str, value, current_raw: int) -> int:
    """Raw register value for a new field value.

    `weekdays` takes a (day, on) pair and changes only that day's bit of the
    current register value.
    """
    if field == "enabled":
        return int(bool(value))
    if field in ("start", "end"):
        return (value.hour << 8) | value.minute
    if field == "mode":
        return MODES_REVERSE[value]
    if field == "power":
        raw = int(round(value * 10))
        if not 0 <= raw <= 1000:
            raise ValueError(f"schedule power out of range: {value}")
        return raw
    if field == "weekdays":
        day, on = value
        bit = 1 << SCHEDULE_WEEKDAY_BITS.index(day)
        mask = current_raw & 0x7F
        return mask | bit if on else mask & ~bit
    raise ValueError(f"unknown schedule field: {field}")


def _minutes(register: int) -> int | None:
    hour, minute = register >> 8, register & 0xFF
    return hour * 60 + minute if hour < 24 and minute < 60 else None


def _week_minutes(regs) -> list[tuple[int, int]]:
    """The week as (start, end) minute ranges in which a schedule is active.

    An end before the start runs past midnight into the next day. The end
    minute itself is free, so 08:00-11:00 and 11:00-14:00 do not overlap.
    """
    start, end, days = _minutes(regs[1]), _minutes(regs[2]), regs[5]
    if start is None or end is None or start == end or days > 0x7F:
        return []
    if end < start:
        end += MINUTES_PER_DAY
    ranges = []
    for bit in range(7):
        if not days & (1 << bit):
            continue
        first, last = bit * MINUTES_PER_DAY + start, bit * MINUTES_PER_DAY + end
        ranges.append((first, min(last, MINUTES_PER_WEEK)))
        if last > MINUTES_PER_WEEK:   # Saturday night into Sunday
            ranges.append((0, last - MINUTES_PER_WEEK))
    return ranges


def schedule_conflict(regs, number: int) -> str | None:
    """Why schedule `number` cannot be active like this, or None.

    `regs` are the 24 registers of SCHEDULE_FULL_BLOCK as they would be after
    the change. Only schedules that are switched on count.
    """
    def schedule(n):
        base = (n - 1) * SCHEDULE_REGISTERS
        return regs[base:base + SCHEDULE_REGISTERS]

    own = schedule(number)
    if own[0] != 1:
        return None
    if own[1] == own[2]:
        return f"Period {number} would start and end at the same time"
    own_ranges = _week_minutes(own)
    for other in SCHEDULE_NUMBERS:
        if other == number or schedule(other)[0] != 1:
            continue
        if any(
            first < other_last and other_first < last
            for first, last in own_ranges
            for other_first, other_last in _week_minutes(schedule(other))
        ):
            content = _decode_content(other, schedule(other)[1:])
            return (
                f"Period {number} would overlap with period {other} "
                f"({content[f'period_{other}_start']}-"
                f"{content[f'period_{other}_end']}), which is switched on"
            )
    return None
