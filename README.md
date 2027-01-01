# Pylontech Force H3X Integration for Home Assistant via Modbus TCP

<!-- ha-marketplace:exclude-start -->
![HACS Custom](https://img.shields.io/badge/HACS-Custom_Repository-orange.svg?style=for-the-badge)
![Version](https://img.shields.io/github/v/release/hbvdh/HA-pylontech-force-H3X?style=for-the-badge&label=version)
![Maintenance](https://img.shields.io/badge/Maintained%3F-yes-green.svg?style=for-the-badge)
<!-- ha-marketplace:exclude-end -->

A native, UI-configurable Home Assistant custom integration for the **Pylontech Force H3X** hybrid inverter and its battery (BMS). It connects directly to the inverter over Modbus TCP and reads dozens of registers in a few well-spaced blocks, so the inverter's Wi-Fi/LAN dongle is not overloaded.

> Originally created by [wietse108](https://github.com/wietse108/HA-pylontech-force-H3X). This repository has since been developed further independently and is maintained here.

---

## ✨ Features

- **UI setup:** add the inverter from the Home Assistant integrations page. No YAML.
- **Efficient polling:** reads the inverter (slave 2) and the BMS (slave 1) every 5 seconds in a few optimised, spaced blocks to prevent Modbus timeouts. Less urgent data is read every few minutes or hourly; see [optional reads](docs/optional-reads.md).
- **Controls:** set the EMS mode, charge/discharge power and SOC limits, and switch the charge/discharge schedules on or off or change them.
- **Verified writes:** every write is read back from the inverter. If the H3X does not confirm it, Home Assistant shows an error instead of a value that was never applied. A write that has started always runs to the end, even when the automation that sent it is cancelled.
- **One device:** all sensors and controls are grouped under a single device, with model, serial number and firmware versions on the device page.
- **Energy Dashboard ready:** energy and power sensors have the correct `state_class` and `device_class`.
- **Resilient connection:** the integration owns the single Modbus connection, reconnects by itself, and polls less often while the dongle does not answer (every 60 s after three failed polls) until it answers again.
- **Checks which H3X answers:** the integration remembers the serial number of your H3X. If another device answers at the configured address (for example after a router change), nothing is written and a Repair issue explains what to do. See [Troubleshooting](#-troubleshooting).
- **Measurement validation:** malformed reads and implausible values are rejected before they reach Home Assistant; energy counters are checked for impossible jumps. See [validation behaviour and limits](docs/telemetry-validation.md).
- **Address changes without losing history:** a new IP address can be entered via **Reconfigure**; entities, history and automations are kept.

## 📊 Included Sensors & Controls

This integration pulls comprehensive data from both the Inverter and the internal Battery Management System (BMS), and allows you to control the system.

**🎛️ Controls & Settings:**
* **EMS Mode Selector:** Switch between modes like `Self-Consumption`, `Back up mode`, and `User mode`. `Dynamic mode` (the Pylontech app's Intelligent Dynamic tariff mode, not in the Modbus document) (raw value 262 = 0x0106) is shown but can only be switched on in the app. The raw register value is available as the `raw_value` attribute; an unknown value is logged once as a warning.
* **Charge/Discharge Power Ref:** Set the exact percentage (-100% to 100%) for battery charging or discharging.
* **SOC Limits:** Sliders for setting the `Charge Limit SOC` and `Discharge Limit SOC (EPS)`.
* **Period Schedules:** Turn your charge/discharge schedules ON/OFF, and change their times, days, mode and power

**📡 Read-Only Sensors:**
* **🌞 Solar (PV):** Voltage, Current, and Power for PV1, PV2, and PV3, plus Total PV Energy.
* **⚡ Grid & AC:** Grid Import/Export, AC Total Power, Load Power, Phase Voltages (R/S/T), AC Frequency, and Total Grid Energy.
* **📶 Per-Phase Grid & Load:** Grid Current and Grid Power per phase (R/S/T), plus derived Load Power per phase (R/S/T) — useful for spotting phase imbalance. Single-phase FH3X: the load uses the inverter's measured active power (`measurement_method: calculated`). Three-phase FH3X: the H3X has no active power per phase, so its active total is split over the phases in proportion to voltage × current (`measurement_method: estimated`); this assumes the same power factor and direction on every phase.
* **🔋 Battery (Inverter perspective):** Charge/Discharge Power, Voltage, Current, SOC, and Total Charge/Discharge Energy.
* **🧠 BMS (Internal):** Cell Voltage Max/Min, BMS Temperature, BMS SOC, State of Health (SOH), and total battery cycles.
* **🔬 Extended battery statistics (optional, off by default):** BMS summary (which cell is highest/lowest, cell temperature min/max, module and cell count, charge/discharge limits, BMS alarm, energy charged/discharged today, terminal temperature, plus insulation resistance as diagnostic), plus all individual cell voltages and cell temperatures. Switch on under **Configure** on the integration card. The cell values are exposed as one average sensor each, with all cells in the `cells` attribute (not recorded).
* **🛠️ Status:** Inverter Status, Battery Status, Grid Mode (Grid-tied / Backup, register 30160), and internal temperatures. Isolation Resistance of the PV/DC side (register 30142, diagnostic). Also diagnostic and off by default: DC Injection Current, Leakage Current, N-PE Voltage and DC Bus Voltage (30141-30145), and the binary sensors Charge Forbidden, Discharge Forbidden and Forced Charge Request (30166-30168, on when the inverter's mask is not 0; the raw mask is an attribute). All come from blocks already read every poll.
* **🔋 EPS (backup) output:** EPS Voltage, Frequency, Power and Output Energy (registers 30170–30181), plus EPS Enabled (diagnostic, read-only, register 40904), from blocks that are already read every poll. EPS Current per phase comes from the extended monitor block (30600, every 5 minutes).
* **🔌 AC-coupled PV / third-party meter:** Third Party Meter Power and Energy (registers 30110/30112, CT2 of a DTSU666-6CT or similar). Plus AC Coupled PV Power (total, and per phase R/S/T) from the extended monitor block (30600, every 5 minutes, newer firmware only).
* **🚨 Faults & warnings (diagnostic):** Inverter Problem (binary), Inverter Faults and Inverter Warnings as readable text with the raw bits as attributes, Fault Code, Warning Code, Firmware Update State.
* **🏷️ Device information:** model, serial number, PCS firmware and BMS/HMI version on the device page, plus diagnostic sensors for the PCS, AFCI, BMS and HMI versions and the PCS rated output power.
* **📏 Grid Import Power Limit (diagnostic):** the import limit configured in the inverter (register 40937, read-only).
* **🧾 Grid Profile, Exception Codes, Clock Drift (diagnostic, disabled by default):** the grid standard with all protection and active power settings as attributes (hourly), the last ten exception codes with names (every 5 min), and the difference between the inverter clock and Home Assistant in seconds (hourly). Read-only. The clock value seen through the dongle can be up to about 10 s old, so Clock Drift shows large deviations (minutes, a clock reset after a power cut) rather than seconds.

**Optional reads.** Some blocks (device information, fault bits, import limit, extended monitor block, battery statistics) are read every few minutes or hourly instead of every 5 seconds. Intervals, what happens when the firmware does not support a block, and logging are described in [docs/optional-reads.md](docs/optional-reads.md).

<!-- ha-marketplace:exclude-start -->
## 📈 Dashboard cards

Ready-made [button-card](https://github.com/custom-cards/button-card) configurations:

- **Power flow card:** animated diagram of PV, grid, battery, H3X and house, with arrows showing the direction of each flow. See [docs/dashboard/power-flow-card](docs/dashboard/power-flow-card/README.md).
- **Battery and cell card:** BMS summary plus every cell per module (voltage, deviation, temperature). Works with any entity prefix and any module count. Needs Extended battery statistics on. See [docs/dashboard/battery-cells-card](docs/dashboard/battery-cells-card/README.md).

---
<!-- ha-marketplace:exclude-end -->

## ⚠️ Important: Charge & Discharge Control

If you want to use **Charge/Discharge Power Ref** to force the battery to charge or discharge, **set `EMS Mode` to `User mode` first**. In any other mode (like `Self-Consumption`) the inverter's own logic overrides the command and resets the value.

**Automations that write to the H3X:** use `mode: queued` instead of `mode: restart`. With `restart`, a new trigger cancels the running automation while it may be writing. The integration finishes the write anyway, but with `queued` each run simply waits for the previous one.

---

## 📊 Energy per day and per month

Six counters, each per day and per month: PV Energy, Grid Import, Grid Export, Battery Charge, Battery Discharge and Third Party Meter Energy, for example `Grid Import Today` and `Grid Import This Month`.

The H3X itself only has lifetime totals. The integration stores the total at the start of each day and month and shows the difference. A restart or crash during the day loses nothing, because the totals keep counting in the H3X.

* The first day and month start counting when you install this version.
* If Home Assistant is off at midnight, the new day starts at the first reading after that. The energy used in between is not in either day; the month is still right, except in the night that a new month begins.
* The `last_reset` attribute shows from which moment a value is counted.

---

## 📅 EMS Charge/Discharge Schedules

The H3X has four charge/discharge schedules. Home Assistant can switch them on or off and change their content, as the Pylontech app does under Device → Setting → Energy Management → Charge/Discharge Time Control. Both work on the same settings in the H3X. Home Assistant reads the content every 5 minutes. The app can take a few minutes to show a change made in Home Assistant; reopen the schedule in the app before you save anything there, so that you do not save old values.

### Switching a schedule on or off
Each schedule has a switch, available by default: `switch.pylontech_force_h3x_period_1` to `_4`. The switch shows the content of the schedule as attributes: `start`, `end`, `mode` (charge or discharge), `power_percent` and `weekdays`.

### Changing a schedule
These entities are **disabled by default**. Enable the ones you need on the device page of the integration. For each period:

| Entity | Type | Value |
| --- | --- | --- |
| Period 1 Start, Period 1 End | time | whole minutes; an end before the start runs past midnight |
| Period 1 Mode | select | Charge or Discharge |
| Period 1 Power | number | 0-100 % |
| Period 1 Monday ... Period 1 Sunday | switch | the days on which the schedule is active |

Every change is written to the H3X at once. To change several fields, switch the schedule off first, change it, and then switch it on again.

### Schedules that are on must not overlap
Home Assistant reads all four schedules from the H3X before each change, and refuses a change that would make two schedules that are switched on overlap. The error names the other schedule. A schedule that is off can have any content; it is checked when you switch it on.

A period may start at the minute another one ends, for example 07:00-11:00 and 11:00-17:00. The check does not apply to changes made in the app. If the schedules cannot be read at that moment, switching on is refused; try again. Switching off always works. Older firmware that does not show the content of the schedules has no check: there the on/off switches keep working, with a warning in the log.

---

<!-- ha-marketplace:exclude-start -->
## 🚀 Installation

### Option 1: Via the Marketplace (recommended)

Since Home Assistant 2026.11, HACS is built in as the **Marketplace**. On older versions the steps are the same in **HACS**.

1. Open the **Marketplace** in Home Assistant. Custom repositories need a connection to GitHub; the Marketplace asks for it the first time.
2. Click the three dots (⋮) in the top right corner and select **Custom repositories**.
3. Paste the URL of this repository, select **Integration** as the type and click **Add**.
4. Search for **Pylontech Force H3X** and click **Download**.
5. **Restart Home Assistant.**

### Option 2: Manual installation

1. Download the latest release from this repository.
2. Copy the `custom_components/pylon_fh3x` folder into your Home Assistant `custom_components` directory.
3. **Restart Home Assistant.**

---
<!-- ha-marketplace:exclude-end -->

## ⚙️ Configuration

1. In Home Assistant, go to **Settings** > **Devices & services**.
2. Click **+ Add Integration**.
3. Search for **Pylontech Force H3X**.
4. Enter the **IP address** of the inverter and the **port** (default `502`).
5. Click **Submit**. The sensors appear right away.

**Afterwards:**
- **Configure** (on the integration card): turn **Extended battery statistics** on or off (BMS summary, all cell voltages and cell temperatures). Off by default. When turned off, these sensors are no longer provided and existing ones become unavailable; you can remove them from the entity list.
- **⋮ → Reconfigure**: change the IP address or port, e.g. when the inverter got a new IP. The connection is tested first; entities and history are kept.

> **⚠️ Modbus TCP allows only one connection.** The dongle usually accepts **one active Modbus connection at a time**. If an old YAML Modbus configuration or another script also reads from the inverter, remove it and restart Home Assistant before adding this integration. Otherwise the connection is refused.

---

## ✅ Tested systems

| Model | PCS firmware | BMS / HMI |
|-------|--------------|-----------|
| FH3X5KHY1PEU | V1.0.0.43 | V0.34 and V0.36 / V0.1 |
| FH3X10KHY3PEU | V1.0.0.26 | V0.34 / V0.1 |

Developed and tested on Home Assistant 2026.11. Other models and firmware versions are likely to work; some optional blocks (such as 30600) are only answered by newer firmware and are then switched off automatically.

The register map used is in [docs/modbus-protocol.md](docs/modbus-protocol.md).

> **ℹ️ One H3X system.** For now, this integration is intended for a single
> Force H3X. Parallel systems, where a second or third H3X runs as a slave of
> the first, have not been tested and are not supported. Only the master has a
> Modbus connection, and it is unknown whether data from the slaves can be read
> through it. In such a setup the values shown may not cover the whole system.

---

## 🐛 Troubleshooting

Logs are under **Settings > System > Logs**. For more detail, open the integration and choose **Enable debug logging**.

**Diagnostics download:** open the integration, choose **⋮ → Download diagnostics**. The file shows the connection state, the state of every optional block, the serial number check, the current values and the last 20 rejected values and last 20 other warnings. The IP address and all serial numbers are left out, also inside the log messages. Nothing extra is read from the H3X for it. Check the file before you share it.

Common issues:
- **`Connection refused` / `Unable to connect to H3X`:** another device or script is already connected to the inverter's Modbus port, or the dongle is offline. The integration keeps trying and resumes by itself.
- **Timeouts:** poor Wi-Fi signal to the inverter dongle. A LAN connection is more reliable.
- **Inverter got a new IP address** (e.g. after a router or firewall change, or the dongle switched between LAN and Wi-Fi): use **⋮ → Reconfigure** on the integration card. Entities and history are kept.
- **`Another H3X answers` under Settings → System → Repairs:** the integration found a different serial number at the configured address. Nothing is read or written until this is cleared up. If your H3X was replaced (e.g. under warranty), open the repair and select **Submit**: the integration continues with the new unit and all entities, history and automations are kept. If it was not replaced, another device took over the address: use **⋮ → Reconfigure** to enter the address of your own H3X.
- **A write shows an error (`The H3X did not confirm …`):** the inverter did not accept or confirm the value. Check that the EMS mode allows it (see *Important: Charge & Discharge Control* above) and try again.
- **`Referenced entities ... are missing or not currently available` right after a restart:** an automation tried to write before the integration had finished starting. Harmless; the next run works.

Feel free to open an issue on this repository if you run into a bug.

---

## 🤝 Contributing & credits

<!-- ha-marketplace:exclude-start -->
Pull requests are welcome: more registers, fixes, improvements or translations.
<!-- ha-marketplace:exclude-end -->

- Original integration by [wietse108](https://github.com/wietse108/HA-pylontech-force-H3X).
- Fault and warning bit names, and a useful cross-check of the register map, come from the official [Pylontech Research integration](https://github.com/Pylontech-Research/HA-pylontech-force-H3X) (MIT).

Licensed under the GNU GPL v3, see [LICENSE](LICENSE).

*Disclaimer: this is a community-built integration and is not officially affiliated with or endorsed by Pylontech.*

---

## 🌐 Language / Taal

The integration's dialogs (setup, Configure, Reconfigure) and its Repair issue support **English** and **Dutch** using Home Assistant's built-in translations. They follow the **language of your Home Assistant user profile**, without a separate language selector.

Sensor and control names, EMS mode choices, and inverter/battery state values are intentionally kept in English, so entity IDs and existing automations stay the same.

**Nederlands:** De vensters (instellen, Configure en Reconfigure) en de Repair-melding volgen de taal van je Home Assistant-gebruikersprofiel. Sensornamen, bediening en statuswaarden blijven Engels, zodat bestaande automatiseringen blijven werken.
