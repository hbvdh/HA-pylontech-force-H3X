# Telemetry validation

The coordinator validates Modbus replies and decoded measurements before returning
data to Home Assistant. A Modbus success response alone does not establish that its
register values are plausible.

## Behaviour on a bad read

- Reject a response with missing, extra or malformed register words before decoding
  it. A word must be an integer between 0 and 65535.
- Remove individual measurements outside their sanity range. Other valid values
  from the same response remain available.
- Calculate PV and load power only after checking their source measurements. A bad
  source also removes the dependent measurement for that poll.
- Return no numeric value for a rejected measurement. The existing sensor returns
  `None`, so Home Assistant shows it as unknown. Do not clamp it to a limit, replace
  it with zero, or repeat the previous measurement as if it were current.
- Accept the next valid measurement immediately. Normal sudden power changes,
  charging, grid export, zero readings and negative temperatures remain supported.
- Log rejected source values with the sensor key, value and reason. Repeated
  rejections of the same key are logged once until a poll clears the rejection.

If no usable data remains, the coordinator reports an update failure through Home
Assistant's existing availability mechanism.

## Sanity ranges

These intentionally broad limits detect corrupt telemetry; they are not device
ratings or protection settings. Limits live in
`custom_components/pylon_fh3x/validation.py`.

| Measurement | Accepted range |
| --- | --- |
| Inverter AC, battery and EPS power | -30,000 to 30,000 W |
| PV Total Power (`pv_total_power`) | 0 to 10,000 W (fork-specific threshold) |
| Calculated PV string power and PV energy-counter rate | Existing 40,000 W sanity bound (unchanged) |
| Grid total power | -1,000,000 to 1,000,000 W |
| Grid power per phase | -350,000 to 350,000 W |
| Battery and BMS stack voltage | 0 to 1,000 V |
| Battery current | -100 to 100 A |
| PV voltage / current | 0 to 1,100 V / 0 to 50 A |
| AC phase voltage / current | 0 to 350 V / 0 to 100 A |
| Grid CT current per phase | -1,000 to 1,000 A |
| AC frequency | 0 to 70 Hz |
| Inverter and heatsink temperature | -50 to 150 degrees C |
| BMS temperature | -50 to 100 degrees C |
| Cell voltage | 0 to 5 V, with minimum no greater than maximum |
| SOC, SOH and SOC settings | 0 to 100 percent |
| Lifetime energy counters | 0 to 10,000,000 kWh, plus growth checks |
| BMS cycle counter | 0 to 65,534, plus growth checks |
| BMS daily charge/discharge energy | 0 to 200 kWh, plus growth checks |
| BMS terminal temperature | -40 to 150 degrees C (wide on purpose: a hot terminal must stay visible) |
| Grid mode (30160) | 0 to 2 |
| DC bus voltage (30141) | 0 to 1,500 V |
| DC injection and leakage current (30143, 30144) | -5,000 to 5,000 mA |
| N-PE voltage (30145) | -400 to 400 V |
| Charge/discharge forbidden masks, forced charge request (30166-30168) | 0 to 65,535 (raw) |

The [register map](modbus-protocol.md)
lists register types, units, scaling, signs and percentage fields. The
[Pylontech Force H3X datasheet](https://shop.kpenergy.se/globalassets/product-sheets/inverters/pylontech/pylontech-force-h3x-hybrid-ess-datasheet-260121-en.pdf)
lists models up to 15 kW, 24 kW PV input, 1,000 V maximum PV voltage, 50 A
continuous battery current and 22.5 kVA peak backup output. The sanity limits allow
margin above these ratings. The separate PV Total Power threshold rejects the >15 kW spikes seen on a 2.5 kW installation. It is a conservative fork-specific filter, not a universal Force H3X rating. Sites with more than 10 kW of PV output must adjust this threshold before using the fork.
The separate CT limits are deliberately much wider:
the grid connection can supply loads beyond the inverter's own rating.

## PV MPPT transition checks

The temporal guard now also monitors PV1/PV2/PV3 voltage and current (registers
30119–30124). A fast change greater than 45 V plus 2 V per elapsed second,
or 4 A plus 0.1 A per elapsed second, within 60 seconds of the previous
accepted sample triggers a second read of block 30100. These are retry
thresholds, **not** permanent PV production or current limits.

When the repeated measurement is plausible, it is used. Two matching unusual
measurements are accepted as a genuine transition. If the retry fails or
does not confirm the transition, the suspect PV source field is omitted,
which also omits the derived PV string power for that poll. Unrelated readings
are still published. This is especially intended to detect the observed
PV1 2.3 → 9.1 A / PV2 188 → 0 V simultaneous glitch. It is possible for a
repeated corrupt reading to pass confirmation; these filters are not a
replacement for a firmware fix.

## Cumulative counters

Energy and cycle counters need two consistent samples at startup. Until then they
are unknown. After startup, compare each counter with its last accepted value and
the actual elapsed time, including time spent missing readings.

PV and battery energy growth follows the corresponding power sanity limit and
allows 0.1 kWh or two float32 precision steps, whichever is larger, for rounding
and batched updates. The **grid import/export lifetime counters** use a separate
**25 kW** equivalent growth limit and **0.02 kWh** tolerance (or two float32
precision steps, whichever is larger). This rejects the observed 206.06 to
206.87 kWh jump in 100 seconds, which would require 29.16 kW average import.
The cycle counter allows 100 cycles per day plus a one-cycle margin.
The **BMS daily charge/discharge counters** come from the BMS summary block,
read every 5 minutes; between reads the cached value repeats in every poll.
Their growth is therefore measured from the time the value last changed, not
from the previous poll, or real growth between two block reads (for example
0.42 kWh in 5 minutes at 5 kW) would look like a spike. The BMS resets them at
its own midnight; that drop counts as a reset like any other counter. The cached
copy of a reading confirms nothing: a reset or the first value after a start
needs a second real reading. For that the block is read again in the next poll
(at most three times in a row), so a confirmation does not take 5 minutes.
In between the last accepted value is shown.
These are corruption checks, not estimates of expected consumption or cycle life.
The 25 kW counter bound allows margin for a 3x25 A connection but may need
adjustment for sites capable of higher grid power.

An impossible increase is rejected even if it repeats, and does not replace the
last accepted baseline. The tighter grid counter bound prevents the observed
single erroneous high reading from blocking subsequent ordinary readings.
It does not repair bad values already stored by Home Assistant. A decrease of 10% or less is rejected, even if it repeats,
until the counter reaches its last accepted value again. This includes small
backward steps such as 2025.52001953125 to 2025.50854492188 kWh.
A decrease of more than 10% needs a second consistent sample before it is accepted
as a counter reset. This matches the reset boundary in
[Home Assistant Recorder](https://github.com/home-assistant/core/blob/2026.9.0/homeassistant/components/sensor/recorder.py#L442).
A single low reading therefore does not create a false reset in Home Assistant.
Missing or out-of-range counter samples clear a
pending confirmation. Baselines are held in memory and confirmed again after an
integration restart.

Read errors that happen to produce plausible values cannot all be identified by
these checks. Repeated, consistent but incorrect startup values or resets can
still pass confirmation. There is no smoothing of otherwise plausible power
measurements. Limits are shared across the supported Force H3X variants rather
than inferred from an individual installation's configuration.

## Installing and verifying the change

Copy the updated `custom_components/pylon_fh3x` folder, including `validation.py`,
into Home Assistant's `custom_components` directory and restart Home Assistant.
Allow two successful polls for energy and cycle counters to appear. Existing bad
history/statistics are not changed by this update.

Run the regression suite from the repository root:

```sh
python -m unittest discover -s tests -v
```

Tests feed simulated register replies through the actual coordinator, including
700,000,000 W spikes, signed integer extremes, invalid floats, malformed replies,
derived sensors, counter spikes/resets and recovery. Home Assistant and transport
imports are stubbed; no physical battery or running Home Assistant is required.
Sensor platform import tests also check the separation between `UnitOfPower` and
`UnitOfApparentPower`. VA sensors must use `UnitOfApparentPower.VOLT_AMPERE`;
using `UnitOfPower.VOLT_AMPERE` prevents the sensor platform from loading.

## Inverter and load power per phase

The H3X reports the AC current per phase without a sign (30132/30134/30136) and no active power per phase. Voltage × current is apparent power (VA), which at low power can be several times the active power (seen live: P −43 W, Q 202 var, S 207 VA). The phase values are therefore derived from the signed active AC total (30100):

- **Single-phase:** that phase gets the AC total itself. `measurement_method: calculated`. Single-phase is taken from the model name (`...1P...`) when known, so a three-phase unit with two failed phases is not mistaken for a single-phase one; otherwise one phase with grid voltage ≥ 100 V means single-phase.
- **Three-phase:** the AC total is split over the live phases in proportion to voltage × current per phase; the rounding remainder goes to the largest phase, so the phases add up to the total exactly. When no phase shows current (below the 0.1 A resolution, standby) while the total is within the tolerance, the total is split evenly. `measurement_method: estimated`. An H3X feeding one phase while taking power from another cannot be reconstructed from these registers.

The power factor register (30106) is not used: the Pylontech cloud portal showed power factor 1.00 while P/S was about 0.2 (the register itself has not been read directly yet).

No phase values are published when the AC total or any phase voltage/current is missing, or when the values contradict each other: more active power than voltage × current allows (tolerance 5 % + 30 W per phase, for the 0.1 A resolution; this also covers no current on any phase with more than the tolerance), or a single-phase model with more than one live phase.


## Small dips of energy counters

Counters that may only rise sometimes come back a little lower: float32 noise on the lifetime counters, and EPS output energy drifting down slowly while the EPS output is not used (seen live: 10 Wh lower in 16 hours). Such a dip used to be rejected, which made the sensor unknown for as long as the value stayed lower — 16 hours for EPS output energy.

A value below the last accepted one, but by less than 10 %, now keeps the last accepted value. The same holds for the confirmation of the first value after a start: a counter that drifts down never gives two rising samples in a row, so a small dip confirms the first value as well (it stayed unknown for 11 minutes before). A drop of more than 10 % is a reset candidate as before (for example the daily counters at midnight). Impossibly fast increases are still rejected.

The validator only knows the values it has seen since Home Assistant started. The counter sensors therefore also restore their last value at startup and apply the same 10 % rule, so Home Assistant never sees a total_increasing sensor go down after a restart.
