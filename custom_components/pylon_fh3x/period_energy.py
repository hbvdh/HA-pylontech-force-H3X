"""Energy per day and per month, derived from the lifetime counters.

The H3X only has lifetime totals. For each of them this remembers the total at
the start of the day and of the month; the difference is what is shown. Only
those start values are stored, once when a new day or month begins: the
lifetime total keeps counting in the H3X, so a restart or a crash of Home
Assistant during the day loses nothing.
"""
from __future__ import annotations

from datetime import datetime

# Lifetime total -> name part of the derived values.
PERIOD_COUNTERS = {
    "pv_total_energy": "pv_energy",
    "total_grid_import": "grid_import",
    "total_grid_export": "grid_export",
    "total_battery_charge": "battery_charge",
    "total_battery_discharge": "battery_discharge",
    "third_party_meter_energy": "third_party_meter_energy",
}
# Period -> how its identifier follows from the local time.
PERIODS = {"today": "%Y-%m-%d", "this_month": "%Y-%m"}

# Lower than this part of the last total is a reset of the counter; a smaller
# dip is float32 noise. Same limit as the validator and Home Assistant.
RESET_RATIO = 0.9


class PeriodEnergy:
    """Keep the start values and turn totals into energy per period."""

    def __init__(self) -> None:
        self._serial: str | None = None
        # {period: {counter: {"id": ..., "start": kWh, "since": ISO time}}}
        self._starts: dict[str, dict[str, dict]] = {p: {} for p in PERIODS}
        # Last total of each counter, only in memory.
        self._last: dict[str, float] = {}

    def load(self, stored) -> None:
        """Take over stored start values; anything unusable is skipped."""
        if not isinstance(stored, dict):
            return
        serial = stored.get("serial")
        self._serial = serial if isinstance(serial, str) else None
        starts = stored.get("starts")
        for period in PERIODS:
            saved = starts.get(period) if isinstance(starts, dict) else None
            for counter, start in (saved.items() if isinstance(saved, dict) else ()):
                if (
                    counter in PERIOD_COUNTERS
                    and isinstance(start, dict)
                    and isinstance(start.get("id"), str)
                    and type(start.get("start")) in (int, float)
                    and _valid_time(start.get("since"))
                ):
                    self._starts[period][counter] = {
                        key: start[key] for key in ("id", "start", "since")
                    }

    def dump(self) -> dict:
        """What has to be stored."""
        return {
            "serial": self._serial,
            "starts": {
                period: {counter: dict(start) for counter, start in starts.items()}
                for period, starts in self._starts.items()
            },
        }

    def since(self, counter: str, period: str) -> datetime | None:
        """Moment from which the current period of a counter is counted."""
        start = self._starts[period].get(counter)
        return datetime.fromisoformat(start["since"]) if start else None

    def update(self, data: dict, now: datetime, serial: str | None) -> bool:
        """Add the energy per period to `data`; True when it must be stored.

        `data` holds validated totals. A total missing from this poll is left
        alone, so its period values are missing from this poll as well.
        """
        changed = False
        if serial is not None and serial != self._serial:
            if self._serial is not None:
                # Another H3X was confirmed: its totals have nothing to do
                # with the start values of the previous one.
                self._starts = {period: {} for period in PERIODS}
                self._last = {}
            self._serial = serial
            changed = True

        for counter, name in PERIOD_COUNTERS.items():
            total = data.get(counter)
            if total is None:
                continue
            last = self._last.get(counter)
            for period, id_format in PERIODS.items():
                period_id = now.strftime(id_format)
                start = self._starts[period].get(counter)
                if start is None or start["id"] != period_id:
                    # Count from the last total before midnight, so nothing
                    # falls between two periods. Unknown after a restart: then
                    # from the first total that is read.
                    begin = total
                    if last is not None and RESET_RATIO * last <= total:
                        begin = min(last, total)
                    start = self._new_start(period, counter, period_id, begin, now)
                    changed = True
                elif total < RESET_RATIO * (start["start"] if last is None else last):
                    # The counter in the H3X started again. Keep what was
                    # already counted in this period when it is known.
                    if last is None:
                        start = self._new_start(period, counter, period_id, total, now)
                    else:
                        start["start"] = total - max(0, last - start["start"])
                    changed = True
                data[f"{name}_{period}"] = round(max(0, total - start["start"]), 3)
            self._last[counter] = total
        return changed

    def _new_start(self, period, counter, period_id, begin, now) -> dict:
        start = {"id": period_id, "start": begin, "since": now.isoformat()}
        self._starts[period][counter] = start
        return start


def _valid_time(value) -> bool:
    try:
        return datetime.fromisoformat(value).tzinfo is not None
    except (TypeError, ValueError):
        return False
