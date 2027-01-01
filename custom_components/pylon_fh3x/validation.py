"""Reject corrupt Force H3X telemetry before publishing coordinator data.

These are deliberately broad sanity limits, not operating/protection settings.
See docs/telemetry-validation.md for their scope and sources.
"""
import logging
import math
import time

_LOGGER = logging.getLogger(__name__)

INVERTER_POWER_LIMIT = 30_000
# A phase counts as connected from this grid voltage (V); a single-phase FH3X
# reports 0 V on S and T.
PHASE_VOLTAGE_MIN = 100
# Allowed excess of |active power| over the summed V x I per phase: 5 % plus
# 30 W per phase (0.1 A current resolution x 230 V is 23 W).
PHASE_POWER_TOLERANCE = 0.05
PHASE_POWER_TOLERANCE_W = 30
PV_POWER_LIMIT = 40_000
# Conservative maximum for the PV Total Power sensor in this fork. Keep
# the existing wider string-power and lifetime counter sanity limits separate.
# Systems with more than 10 kW of actual PV must raise this threshold.
PV_TOTAL_POWER_LIMIT = 10_000
# The CT measures the whole installation, not just the inverter output.
GRID_POWER_LIMIT = 1_000_000
# Grid lifetime counters need a tighter limit than instantaneous CT readings.
# This 25 kW sanity bound is not an H3X control or protection setting.
GRID_COUNTER_POWER_LIMIT = 25_000
GRID_COUNTER_TOLERANCE_KWH = 0.02
GRID_ENERGY_COUNTERS = {"total_grid_import", "total_grid_export"}
# Match HA Recorder's reset boundary for TOTAL_INCREASING. Smaller dips
# must never be published as resets, even when the same bad read repeats.
COUNTER_RESET_RATIO = 0.9

VALUE_RANGES = {
    "ac_total_power": (-INVERTER_POWER_LIMIT, INVERTER_POWER_LIMIT),
    "battery_power": (-INVERTER_POWER_LIMIT, INVERTER_POWER_LIMIT),
    "eps_power": (-INVERTER_POWER_LIMIT, INVERTER_POWER_LIMIT),
    "eps_voltage": (0, 350),
    "eps_frequency": (0, 70),
    "eps_enable": (0, 1),
    **{f"eps_current_{phase}": (0, 100) for phase in "rst"},
    "bms_max_charge_voltage": (0, 1000),
    "bms_min_discharge_voltage": (0, 1000),
    "bms_max_charge_current": (0, 500),
    "bms_max_discharge_current": (-500, 500),
    "bms_cell_voltage_delta": (0, 1000),
    "bms_cell_temperature_max": (-40, 100),
    "bms_cell_temperature_min": (-40, 100),
    # A module is a series string of cells (e.g. 32 x 3.3 V = ~105 V on the
    # FH3X battery), not a 48 V module.
    "bms_module_voltage_max": (0, 300),
    "bms_module_voltage_min": (0, 300),
    "bms_module_temperature_max": (-40, 100),
    "bms_module_temperature_min": (-40, 100),
    "bms_remaining_energy": (0, 1000),
    # Wide on purpose: a really hot terminal must still be shown.
    "bms_terminal_temperature_max": (-40, 150),
    "bms_terminal_temperature_min": (-40, 150),
    "bms_insulation_resistance": (0, 0xFFFF),
    "bms_insulation_error_level": (0, 0xFFFF),
    "isolation_resistance": (0, 0xFFFF),
    "dc_bus_voltage": (0, 1500),
    "dc_injection_current": (-5000, 5000),
    "leakage_current": (-5000, 5000),
    "n_pe_voltage": (-400, 400),
    "charge_forbidden_mask": (0, 0xFFFF),
    "discharge_forbidden_mask": (0, 0xFFFF),
    "forced_charge_request": (0, 0xFFFF),
    "grid_mode": (0, 2),
    "bms_module_count": (0, 100),
    "bms_cell_count": (0, 1000),
    "grid_total_power": (-GRID_POWER_LIMIT, GRID_POWER_LIMIT),
    "pv_total_power": (0, PV_TOTAL_POWER_LIMIT),
    "battery_voltage": (0, 1000),
    "bms_voltage": (0, 1000),
    "battery_current": (-100, 100),
    "ac_frequency": (0, 70),
    "inverter_temperature": (-50, 150),
    "heatsink_temperature": (-50, 150),
    "bms_temperature": (-50, 100),
    "bms_cell_voltage_min": (0, 5),
    "bms_cell_voltage_max": (0, 5),
    "battery_soc": (0, 100),
    "bms_soc": (0, 100),
    "bms_soh": (0, 100),
    "bms_cycles": (0, 65534),
    "inverter_status": (0, 2),
    "charge_discharge_power": (-1000, 1000),
    "charge_limit_soc": (0, 100),
    "discharge_limit_soc": (0, 100),
    "meter_export_power_max": (-GRID_POWER_LIMIT, 0),
    "heat_pump": (0, 1),
    **{f"period_{n}": (0, 1) for n in range(1, 5)},
    **{f"pv{n}_voltage": (0, 1100) for n in range(1, 4)},
    **{f"pv{n}_current": (0, 50) for n in range(1, 4)},
    **{f"grid_voltage_{phase}": (0, 350) for phase in "rst"},
    **{f"ac_current_{phase}": (0, 100) for phase in "rst"},
    **{f"grid_current_{phase}": (-1000, 1000) for phase in "rst"},
    **{f"grid_power_{phase}": (-350_000, 350_000) for phase in "rst"},
    # Optional reads (third-party meter / AC-coupled PV, faults, limits).
    "third_party_meter_power": (-PV_POWER_LIMIT, PV_POWER_LIMIT),
    "acc_power_total": (-PV_POWER_LIMIT, PV_POWER_LIMIT),
    **{f"acc_power_{phase}": (-PV_POWER_LIMIT, PV_POWER_LIMIT) for phase in "rst"},
    "grid_import_power_limit": (0, GRID_POWER_LIMIT),
    "fault_code": (0, 0xFFFF),
    "warning_code": (0, 0xFFFF),
    "firmware_update_state": (0, 0xFFFF),
}

# Maximum counter growth per second. Lifetime grid counters use a tighter
# bound than instantaneous CT power measurements.
COUNTER_RATES = {
    "pv_total_energy": PV_POWER_LIMIT / 3_600_000,
    "total_grid_import": GRID_COUNTER_POWER_LIMIT / 3_600_000,
    "total_grid_export": GRID_COUNTER_POWER_LIMIT / 3_600_000,
    "total_battery_charge": INVERTER_POWER_LIMIT / 3_600_000,
    "total_battery_discharge": INVERTER_POWER_LIMIT / 3_600_000,
    "third_party_meter_energy": PV_POWER_LIMIT / 3_600_000,
    "eps_output_energy": INVERTER_POWER_LIMIT / 3_600_000,
    # Daily BMS counters: a drop to ~0 at the BMS midnight is a reset and is
    # confirmed by the next sample, like any other counter reset.
    "bms_charge_energy_today": INVERTER_POWER_LIMIT / 3_600_000,
    "bms_discharge_energy_today": INVERTER_POWER_LIMIT / 3_600_000,
    "bms_cycles": 100 / 86400,
}
VALUE_RANGES.update({key: (0, 10_000_000) for key in COUNTER_RATES if key != "bms_cycles"})
# A daily counter never comes near the lifetime limit above.
VALUE_RANGES.update({key: (0, 200) for key in ("bms_charge_energy_today", "bms_discharge_energy_today")})

# Counters that only a slow optional block refreshes: between reads the
# cached value repeats in every poll (see `repeated` in validate()). Their
# allowed growth is measured from
# when the value last changed, not from the previous poll, or real growth
# between two block reads would look like a spike.
SLOW_COUNTERS = {"bms_charge_energy_today", "bms_discharge_energy_today"}


class TelemetryValidator:
    """Filter each poll without filling gaps with stale or fabricated numbers."""

    def __init__(self):
        # 1 or 3 when known from the model name (set by the coordinator).
        self.phase_count: int | None = None
        self._counters = {}
        self._pending_counters = {}
        self._invalid_keys = set()
        # Reset candidates dropped without a warning, waiting for the next
        # sample: key -> (candidate value, last accepted value).
        self._unconfirmed_resets = {}

    @staticmethod
    def _counter_step_valid(key, previous, current, elapsed):
        # Float32 counters lose precision as lifetime totals grow. Allow two
        # float32 ULPs as well as the device's small, batched counter updates.
        tolerance = 1 if key == "bms_cycles" else max(
            GRID_COUNTER_TOLERANCE_KWH if key in GRID_ENERGY_COUNTERS else 0.1,
            2 ** (math.frexp(max(previous, current))[1] - 23),
        )
        return 0 <= current - previous <= COUNTER_RATES[key] * max(0, elapsed) + tolerance

    def _counter_valid(self, key, value, now):
        previous = self._counters.get(key)
        if previous is not None:
            last_value, last_time = previous
            if self._counter_step_valid(key, last_value, value, now - last_time):
                if not (key in SLOW_COUNTERS and value == last_value):
                    self._counters[key] = (value, now)
                self._pending_counters.pop(key, None)
                return True
            # Reject impossible increases and small dips even when repeated.
            # Only a drop of more than 10% can be a reset candidate.
            if value >= COUNTER_RESET_RATIO * last_value:
                self._pending_counters.pop(key, None)
                return False

        # Confirm startup values and genuine meter resets with a second
        # consecutive, consistent sample before exposing a TOTAL_INCREASING.
        pending = self._pending_counters.get(key)
        if pending is not None and self._counter_step_valid(
            key, pending[0], value, now - pending[1]
        ):
            self._counters[key] = (value, now)
            self._pending_counters.pop(key, None)
            return True
        if pending is not None and COUNTER_RESET_RATIO * pending[0] <= value < pending[0]:
            # A counter drifting down (EPS output energy) never gives two
            # rising samples in a row. A small dip confirms the candidate too;
            # the higher value is kept, and validate() shows that one.
            self._counters[key] = (pending[0], now)
            self._pending_counters.pop(key, None)
            return True
        self._pending_counters[key] = (value, now)
        return False

    @staticmethod
    def _warn_unconfirmed_reset(key, value):
        _LOGGER.warning(
            "Ignored Pylontech value %s=%r: counter reset was not confirmed "
            "by the next reading", key, value,
        )

    @staticmethod
    def phase_count_from_model(model) -> int | None:
        """1 or 3 from the model name (FH3X5KHY1PEU -> 1), None if unknown."""
        text = (model or "").upper().replace("-", "")
        if "1P" in text:
            return 1
        if "3P" in text:
            return 3
        return None

    def _derive_phase_power(self, data):
        """Inverter power and house load per phase (ac_power_x, load_power_x).

        The H3X has no active power register per phase, only the unsigned AC
        current per phase (30132/30134/30136). Voltage x current is apparent
        power (VA), not active power (W): at low power the H3X runs at a poor
        power factor (seen live: P -43 W, Q 202 var, S 207 VA), so V x I was
        far too high and so was Load Power per phase. Instead:

        - single-phase: that phase gets the active AC total (30100) itself:
          measured, signed. Taken from the model name (..1P..) when known, so
          a three-phase unit with two failed phases is not mistaken for a
          single-phase one; otherwise from the phase voltages;
        - three-phase: the active AC total is split in proportion to V x I per
          phase, the rounding remainder going to the largest phase, so the
          phases always add up to the total exactly. The split
          assumes the same power factor and direction on every phase, so it is
          an estimate. An H3X that feeds one phase while taking power from
          another cannot be reconstructed from these registers.

        The power factor register (30106) is deliberately not used: the
        Pylontech cloud portal showed power factor 1.00 while P/S was about
        0.2 (the register itself has not been read directly yet).

        Nothing is derived when the AC total is missing, a phase value is
        missing, or the values contradict each other: more active power than
        V x I allows (tolerance 5 % + 30 W per phase), or a single-phase model
        with more than one live phase. No current reading on any phase with a
        total within the tolerance (standby below the 0.1 A resolution) is not
        a contradiction: the total is then split evenly over the live phases.
        """
        ac_total = data.get("ac_total_power")
        keys = [(f"grid_voltage_{p}", f"ac_current_{p}") for p in "rst"]
        if ac_total is None or any(v not in data or c not in data for v, c in keys):
            return
        va = {p: data[v] * data[c] for p, (v, c) in zip("rst", keys)}
        if any(x > INVERTER_POWER_LIMIT for x in va.values()):
            return
        live = [p for p in "rst" if data[f"grid_voltage_{p}"] >= PHASE_VOLTAGE_MIN]
        if not live:
            return
        single = self.phase_count == 1 if self.phase_count else len(live) == 1
        if single and len(live) != 1:
            return  # single-phase model, but not one live phase: inconsistent
        total_va = sum(va[p] for p in live)
        tolerance = total_va * PHASE_POWER_TOLERANCE + PHASE_POWER_TOLERANCE_W * len(live)
        if abs(ac_total) > total_va + tolerance:
            return  # more active power than the currents allow: inconsistent
        power = {p: 0 for p in "rst"}
        if single:
            power[live[0]] = round(ac_total)
            method = "calculated"
        else:
            if total_va > 0:
                weights = {p: va[p] / total_va for p in live}
            else:
                # No current reading on any phase (0.1 A resolution) while the
                # total is within the tolerance (standby): split evenly.
                weights = {p: 1 / len(live) for p in live}
            for p in live:
                power[p] = round(ac_total * weights[p])
            # Rounding remainder to the largest phase: the sum equals the total.
            largest = max(live, key=lambda p: weights[p])
            power[largest] += round(ac_total) - sum(power[p] for p in live)
            method = "estimated"
        for p in "rst":
            data[f"ac_power_{p}"] = power[p]
            grid_power = f"grid_power_{p}"
            if grid_power in data:
                data[f"load_power_{p}"] = power[p] + data[grid_power]
        data["phase_power_method"] = method

    def awaits_confirmation(self, keys) -> bool:
        """True when one of these counters needs one more reading."""
        return any(key in self._pending_counters for key in keys)

    def validate(self, sample, repeated=frozenset()):
        """Return valid source values and derive power only from those values.

        `repeated`: counters whose value is the cached copy of an earlier
        reading. A copy confirms nothing, so it is not judged again; the last
        accepted value is shown.
        """
        data = dict(sample)
        rejected = set()
        now = time.monotonic()

        def reject(key, reason):
            value = data.pop(key)
            rejected.add(key)
            if key not in self._invalid_keys:
                _LOGGER.warning("Ignoring Pylontech value %s=%r: %s", key, value, reason)

        for key, (minimum, maximum) in VALUE_RANGES.items():
            if key in data and (
                not isinstance(data[key], (int, float))
                or not math.isfinite(data[key])
                or not minimum <= data[key] <= maximum
            ):
                reject(key, f"outside sanity range [{minimum}, {maximum}]")

        for key in COUNTER_RATES:
            if key in repeated and key in data:
                if key in self._counters:
                    data[key] = self._counters[key][0]
                else:
                    data.pop(key)
                continue
            unconfirmed = self._unconfirmed_resets.pop(key, None)
            if key not in data:
                self._pending_counters.pop(key, None)
                if unconfirmed is not None:
                    self._warn_unconfirmed_reset(key, unconfirmed[0])
                continue
            previous = self._counters.get(key)
            had_candidate = key in self._pending_counters
            if self._counter_valid(key, data[key], now):
                # Confirmed on a small dip: show the confirmed (higher) value.
                data[key] = max(data[key], self._counters[key][0])
                # Back in the old range: the drop was a bad reading, not a reset.
                if unconfirmed is not None and (
                    data[key] >= COUNTER_RESET_RATIO * unconfirmed[1]
                ):
                    self._warn_unconfirmed_reset(key, unconfirmed[0])
            elif previous is None:
                # A first sample is expected at startup; do not warn about it.
                data.pop(key)
            elif COUNTER_RESET_RATIO * previous[0] <= data[key] < previous[0]:
                # A small dip of a counter that may only rise (float32 noise,
                # or a counter that drifts down while it is not in use, seen
                # on EPS output energy): keep the last accepted value instead
                # of making the sensor unknown. Not a reset (that is >10 %).
                data[key] = previous[0]
            elif key in self._pending_counters and not had_candidate:
                # First sample of a possible reset (e.g. the daily counters at
                # midnight): hold it back quietly. A warning follows only when
                # the next sample does not confirm it.
                self._unconfirmed_resets[key] = (data.pop(key), previous[0])
            else:
                reject(key, "implausible counter change or unconfirmed reset")

        if ("bms_cell_voltage_min" in data and "bms_cell_voltage_max" in data
                and data["bms_cell_voltage_min"] > data["bms_cell_voltage_max"]):
            reject("bms_cell_voltage_min", "minimum exceeds maximum cell voltage")
            reject("bms_cell_voltage_max", "minimum exceeds maximum cell voltage")

        # Firmware status strings are retained; numerical telemetry is checked
        # above. Do not infer measurement validity from charging/idle status.
        self._invalid_keys = rejected

        if "ac_total_power" in data and "grid_total_power" in data:
            data["load_power"] = data["ac_total_power"] + data["grid_total_power"]
        for n in range(1, 4):
            voltage, current = f"pv{n}_voltage", f"pv{n}_current"
            if voltage in data and current in data:
                power = data[voltage] * data[current]
                if power <= PV_POWER_LIMIT:
                    data[f"pv{n}_power"] = power
        self._derive_phase_power(data)
        return data
