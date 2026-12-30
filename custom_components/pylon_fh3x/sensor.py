"""Sensor platform for Pylontech Force H3X."""
import math

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfFrequency,
    UnitOfPower,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.const import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .alarms import (
    EXCEPTION_CODE_NAMES,
    FIRMWARE_UPDATE_STATE_MAP,
    GRID_MODE_MAP,
    PCS_FAULTS,
    PCS_WARNINGS,
    active_issues,
    combined_bits,
    issues_state,
)
from .device import device_info, unique_id_base
from .const import DOMAIN, GRID_PROFILE_PREFIX
from .period_energy import PERIOD_COUNTERS

# All sensors are defined here. Each 'key' must match exactly the key
# coordinator.py uses in the data dictionary.
SENSOR_TYPES: tuple[SensorEntityDescription, ...] = (
    # --- Status sensors ---
    SensorEntityDescription(
        key="inverter_status",
        name="Inverter Status",
        icon="mdi:information-outline",
    ),
    SensorEntityDescription(
        key="battery_status",
        name="Battery Status",
        icon="mdi:battery-information",
    ),

    # --- PV (Zonnepanelen) ---
    SensorEntityDescription(
        key="pv1_voltage", name="PV1 Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="pv1_current", name="PV1 Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="pv2_voltage", name="PV2 Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="pv2_current", name="PV2 Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="pv3_voltage", name="PV3 Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="pv3_current", name="PV3 Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="pv_total_power", name="PV Total Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="pv_total_energy", name="PV Total Energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),

    #pv power
    SensorEntityDescription(
        key="pv1_power", name="PV1 Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="pv2_power", name="PV2 Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="pv3_power", name="PV3 Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),

    # --- Power & Net ---
    SensorEntityDescription(
        key="ac_total_power", name="AC Total Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="grid_total_power", name="Grid Total Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="load_power", name="Load Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="total_grid_import", name="Total Grid Import",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    SensorEntityDescription(
        key="total_grid_export", name="Total Grid Export",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    SensorEntityDescription(
        key="grid_voltage_r", name="Grid Voltage R",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="grid_voltage_s", name="Grid Voltage S",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="grid_voltage_t", name="Grid Voltage T",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="grid_current_r", name="Grid Current R",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="grid_current_s", name="Grid Current S",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="grid_current_t", name="Grid Current T",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="grid_power_r", name="Grid Power R",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="grid_power_s", name="Grid Power S",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="grid_power_t", name="Grid Power T",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="load_power_r", name="Load Power R",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="load_power_s", name="Load Power S",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="load_power_t", name="Load Power T",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="ac_frequency", name="AC Frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
    ),

    # --- Battery (inverter registers) ---
    SensorEntityDescription(
        key="battery_power", name="Battery Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="battery_voltage", name="Battery Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="battery_current", name="Battery Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="battery_soc", name="Battery SOC",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="total_battery_charge", name="Total Battery Charge",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    SensorEntityDescription(
        key="total_battery_discharge", name="Total Battery Discharge",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),

    # --- BMS Registers ---
    SensorEntityDescription(
        key="bms_voltage", name="BMS Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="bms_temperature", name="BMS Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="bms_soc", name="BMS SOC",
        native_unit_of_measurement=PERCENTAGE,
        device_class=SensorDeviceClass.BATTERY,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="bms_soh", name="BMS SOH",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:battery-heart-variant",
    ),
    SensorEntityDescription(
        key="bms_cycles", name="BMS Cycles",
        state_class=SensorStateClass.TOTAL_INCREASING,
        icon="mdi:battery-sync",
    ),
    SensorEntityDescription(
        key="bms_cell_voltage_max", name="BMS Cell Voltage Max",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=3,
    ),
    SensorEntityDescription(
        key="bms_cell_voltage_min", name="BMS Cell Voltage Min",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=3,
    ),
    
    # --- Inverter general ---
    SensorEntityDescription(
        key="inverter_temperature", name="Inverter Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),

    SensorEntityDescription(
        key="heatsink_temperature", name="Heatsink Temperature",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
    ),

    # --- EPS (backup) output, registers 30170-30181 ---
    SensorEntityDescription(
        key="eps_voltage", name="EPS Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="eps_frequency", name="EPS Frequency",
        native_unit_of_measurement=UnitOfFrequency.HERTZ,
        device_class=SensorDeviceClass.FREQUENCY,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="eps_power", name="EPS Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="eps_output_energy", name="EPS Output Energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
    ),
)


# --- Optional 30600 block: AC-coupled PV (only when READ_MONITOR_EXT is on) ---
# Disabled by default: the Third Party Meter values already cover AC-coupled PV.
ACC_SENSOR_TYPES: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="acc_power_total", name="AC Coupled PV Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
    ),
    *(
        SensorEntityDescription(
            key=f"acc_power_{phase}", name=f"AC Coupled PV Power {phase.upper()}",
            native_unit_of_measurement=UnitOfPower.WATT,
            device_class=SensorDeviceClass.POWER,
            state_class=SensorStateClass.MEASUREMENT,
            entity_registry_enabled_default=False,
        )
        for phase in "rst"
    ),
)

# --- Optional 30600 block: EPS current (only when READ_MONITOR_EXT is on) ---
EPS_CURRENT_SENSOR_TYPES: tuple[SensorEntityDescription, ...] = tuple(
    SensorEntityDescription(
        key=f"eps_current_{phase}", name=f"EPS Current {phase.upper()}",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        # S and T only exist on a three-phase H3X
        entity_registry_enabled_default=(phase == "r"),
    )
    for phase in "rst"
)

# --- Optional BMS system block 0x1100 (only when READ_BMS_SYSTEM is on) -------
def _bms_diag(key, name, **kwargs):
    """Diagnostic BMS sensor, disabled by default."""
    return SensorEntityDescription(
        key=key, name=name, entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False, **kwargs,
    )


BMS_SYSTEM_SENSOR_TYPES: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="bms_cell_voltage_delta", name="BMS Cell Voltage Delta",
        native_unit_of_measurement="mV", state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:battery-sync",
    ),
    SensorEntityDescription(
        key="bms_cell_temperature_max", name="BMS Cell Temperature Max",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="bms_cell_temperature_min", name="BMS Cell Temperature Min",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="bms_max_charge_current", name="BMS Max Charge Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="bms_max_discharge_current", name="BMS Max Discharge Current",
        native_unit_of_measurement=UnitOfElectricCurrent.AMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    SensorEntityDescription(
        key="bms_remaining_energy", name="BMS Remaining Energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY_STORAGE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=2,
    ),
    _bms_diag("bms_cell_voltage_max_cell", "BMS Cell Voltage Max Cell", icon="mdi:numeric"),
    _bms_diag("bms_cell_voltage_min_cell", "BMS Cell Voltage Min Cell", icon="mdi:numeric"),
    _bms_diag("bms_cell_temperature_max_cell", "BMS Cell Temperature Max Cell", icon="mdi:numeric"),
    _bms_diag("bms_cell_temperature_min_cell", "BMS Cell Temperature Min Cell", icon="mdi:numeric"),
    _bms_diag(
        "bms_module_voltage_max", "BMS Module Voltage Max",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE, suggested_display_precision=2,
    ),
    _bms_diag(
        "bms_module_voltage_min", "BMS Module Voltage Min",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE, suggested_display_precision=2,
    ),
    _bms_diag("bms_module_voltage_max_module", "BMS Module Voltage Max Module", icon="mdi:numeric"),
    _bms_diag("bms_module_voltage_min_module", "BMS Module Voltage Min Module", icon="mdi:numeric"),
    _bms_diag(
        "bms_module_temperature_max", "BMS Module Temperature Max",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE, suggested_display_precision=1,
    ),
    _bms_diag(
        "bms_module_temperature_min", "BMS Module Temperature Min",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE, suggested_display_precision=1,
    ),
    _bms_diag(
        "bms_max_charge_voltage", "BMS Max Charge Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE, suggested_display_precision=1,
    ),
    _bms_diag(
        "bms_min_discharge_voltage", "BMS Min Discharge Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE, suggested_display_precision=1,
    ),
    _bms_diag("bms_module_count", "BMS Module Count", icon="mdi:counter"),
    _bms_diag("bms_cell_count", "BMS Cell Count", icon="mdi:counter"),
    _bms_diag("bms_basic_status", "BMS Basic Status", icon="mdi:information-outline"),
    _bms_diag("bms_protection_status", "BMS Protection Status", icon="mdi:shield-alert-outline"),
    _bms_diag("bms_alarm_status_1", "BMS Alarm Status 1", icon="mdi:alert-outline"),
    _bms_diag("bms_alarm_status_2", "BMS Alarm Status 2", icon="mdi:alert-outline"),
    _bms_diag("bms_error_code_1", "BMS Error Code 1", icon="mdi:alert-circle-outline"),
    _bms_diag("bms_error_code_2", "BMS Error Code 2", icon="mdi:alert-circle-outline"),
    _bms_diag("bms_charge_forbidden", "BMS Charge Forbidden", icon="mdi:battery-off-outline"),
    _bms_diag("bms_discharge_forbidden", "BMS Discharge Forbidden", icon="mdi:battery-off-outline"),
    _bms_diag("bms_force_charge_request", "BMS Force Charge Request", icon="mdi:battery-alert"),
    _bms_diag("bms_balance_charge_request", "BMS Balance Charge Request", icon="mdi:battery-sync"),
    # Daily counters, reset by the BMS at its midnight.
    SensorEntityDescription(
        key="bms_charge_energy_today", name="BMS Charge Energy Today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING, suggested_display_precision=2,
    ),
    SensorEntityDescription(
        key="bms_discharge_energy_today", name="BMS Discharge Energy Today",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING, suggested_display_precision=2,
    ),
    # Temperature of the battery power terminals (hot terminal = bad contact).
    SensorEntityDescription(
        key="bms_terminal_temperature_max", name="BMS Terminal Temperature Max",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    _bms_diag(
        "bms_terminal_temperature_min", "BMS Terminal Temperature Min",
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    _bms_diag("bms_terminal_temperature_max_channel", "BMS Terminal Temperature Max Channel", icon="mdi:numeric"),
    _bms_diag("bms_terminal_temperature_min_channel", "BMS Terminal Temperature Min Channel", icon="mdi:numeric"),
    _bms_diag(
        "bms_insulation_resistance", "BMS Insulation Resistance",
        native_unit_of_measurement="kΩ", state_class=SensorStateClass.MEASUREMENT,
        icon="mdi:omega",
    ),
    _bms_diag("bms_insulation_error_level", "BMS Insulation Error Level", icon="mdi:alert-outline"),
)

# --- Optional reads: third-party meter, codes, limits -------------------------
OPTIONAL_SENSOR_TYPES: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="third_party_meter_power", name="Third Party Meter Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
    ),
    SensorEntityDescription(
        key="third_party_meter_energy", name="Third Party Meter Energy",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
    ),
    SensorEntityDescription(
        key="grid_import_power_limit", name="Grid Import Power Limit",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:transmission-tower-import",
    ),
    SensorEntityDescription(
        key="fault_code", name="Fault Code",
        entity_category=EntityCategory.DIAGNOSTIC, icon="mdi:alert-circle-outline",
    ),
    SensorEntityDescription(
        key="warning_code", name="Warning Code",
        entity_category=EntityCategory.DIAGNOSTIC, icon="mdi:alert-outline",
    ),
)


# --- Static device information (re-read hourly) -----------------------------
FIRMWARE_UPDATE_STATE_SENSOR = SensorEntityDescription(
    key="firmware_update_state", name="Firmware Update State",
    entity_category=EntityCategory.DIAGNOSTIC, icon="mdi:update",
)

# 30160, in the battery block read every poll: on the grid or on backup.
GRID_MODE_SENSOR = SensorEntityDescription(
    key="grid_mode", name="Grid Mode", icon="mdi:transmission-tower",
)

# 30142, in the main block read every poll. PV/DC insulation to earth.
ISOLATION_RESISTANCE_SENSOR = SensorEntityDescription(
    key="isolation_resistance", name="Isolation Resistance",
    native_unit_of_measurement="kΩ", state_class=SensorStateClass.MEASUREMENT,
    entity_category=EntityCategory.DIAGNOSTIC,
    entity_registry_enabled_default=False, icon="mdi:omega",
)

def _diag(key, name, **kwargs):
    """Diagnostic sensor, disabled by default."""
    return SensorEntityDescription(
        key=key, name=name, entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False, **kwargs,
    )


# 30141/30143-30145, in the main block read every poll: no extra Modbus
# traffic. Health values for the DC side and the earth connection.
DIAGNOSTIC_SENSOR_TYPES: tuple[SensorEntityDescription, ...] = (
    _diag(
        "dc_injection_current", "DC Injection Current",
        native_unit_of_measurement=UnitOfElectricCurrent.MILLIAMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT, icon="mdi:current-dc",
    ),
    _diag(
        "leakage_current", "Leakage Current",
        native_unit_of_measurement=UnitOfElectricCurrent.MILLIAMPERE,
        device_class=SensorDeviceClass.CURRENT,
        state_class=SensorStateClass.MEASUREMENT, icon="mdi:flash-alert-outline",
    ),
    _diag(
        "n_pe_voltage", "N-PE Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
    _diag(
        "dc_bus_voltage", "DC Bus Voltage",
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
    ),
)

# Grid profile, exception codes and clock (optional reads, all disabled by
# default): see READ_GRID_PROFILE / READ_EXCEPTION_CODES / READ_CLOCK.
GRID_PROFILE_SENSOR = _diag("grid_profile", "Grid Profile", icon="mdi:transmission-tower")
EXCEPTION_CODES_SENSOR = _diag(
    "exception_codes", "Exception Codes", icon="mdi:alert-octagon-outline"
)
CLOCK_DRIFT_SENSOR = _diag(
    "clock_drift", "Clock Drift",
    native_unit_of_measurement=UnitOfTime.SECONDS,
    state_class=SensorStateClass.MEASUREMENT, icon="mdi:clock-alert-outline",
)
# Grid standards by number (30045). Only the one seen so far is named.
GRID_STANDARDS = {5: "NL EN 50549-1:2019"}

IDENTITY_SENSOR_TYPES: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="pcs_software_version", name="PCS Software Version",
        entity_category=EntityCategory.DIAGNOSTIC, icon="mdi:chip",
    ),
    SensorEntityDescription(
        key="pcs_afci_firmware_version", name="AFCI Firmware Version",
        entity_category=EntityCategory.DIAGNOSTIC, icon="mdi:chip",
    ),
    SensorEntityDescription(
        key="bms_main_version", name="BMS Main Version",
        entity_category=EntityCategory.DIAGNOSTIC, icon="mdi:chip",
    ),
    SensorEntityDescription(
        key="bms_hmi_version", name="BMS HMI Version",
        entity_category=EntityCategory.DIAGNOSTIC, icon="mdi:chip",
    ),
    SensorEntityDescription(
        key="pcs_max_output_power", name="PCS Max Output Power",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        entity_category=EntityCategory.DIAGNOSTIC,
    ),
)

# --- Decoded fault / warning bits ------------------------------------------------
ISSUE_SENSOR_TYPES: tuple[SensorEntityDescription, ...] = (
    SensorEntityDescription(
        key="fault_bits", name="Inverter Faults",
        entity_category=EntityCategory.DIAGNOSTIC, icon="mdi:alert-circle",
    ),
    SensorEntityDescription(
        key="warning_bits", name="Inverter Warnings",
        entity_category=EntityCategory.DIAGNOSTIC, icon="mdi:alert",
    ),
)


# Individual cells: one average sensor per block, every cell as attribute.
BMS_CELL_VOLTAGES_SENSOR = SensorEntityDescription(
    key="bms_cell_voltage_avg", name="BMS Cell Voltage Average",
    native_unit_of_measurement=UnitOfElectricPotential.VOLT,
    device_class=SensorDeviceClass.VOLTAGE,
    state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=3,
)
BMS_CELL_TEMPERATURES_SENSOR = SensorEntityDescription(
    key="bms_cell_temperature_avg", name="BMS Cell Temperature Average",
    native_unit_of_measurement=UnitOfTemperature.CELSIUS,
    device_class=SensorDeviceClass.TEMPERATURE,
    state_class=SensorStateClass.MEASUREMENT, suggested_display_precision=1,
)


LOAD_PHASE_KEYS = ("load_power_r", "load_power_s", "load_power_t")


PERIOD_COUNTER_NAMES = {
    "pv_total_energy": ("PV Energy", "mdi:solar-power"),
    "total_grid_import": ("Grid Import", "mdi:transmission-tower-export"),
    "total_grid_export": ("Grid Export", "mdi:transmission-tower-import"),
    "total_battery_charge": ("Battery Charge", "mdi:battery-arrow-up"),
    "total_battery_discharge": ("Battery Discharge", "mdi:battery-arrow-down"),
    "third_party_meter_energy": ("Third Party Meter Energy", "mdi:meter-electric"),
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Pylontech sensor based on a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    # Create a PylontechSensor for each description above
    descriptions = (
        SENSOR_TYPES + OPTIONAL_SENSOR_TYPES + (ISOLATION_RESISTANCE_SENSOR,)
        + DIAGNOSTIC_SENSOR_TYPES
    )
    # AC-coupled PV only exists when the 30600 block is read; otherwise these
    # sensors would stay empty.
    if getattr(coordinator, "ac_coupled_pv_enabled", False):
        descriptions += ACC_SENSOR_TYPES
    if getattr(coordinator, "eps_current_enabled", False):
        descriptions += EPS_CURRENT_SENSOR_TYPES
    if getattr(coordinator, "bms_system_enabled", False):
        descriptions += BMS_SYSTEM_SENSOR_TYPES
    def sensor_class(description):
        if description.key in LOAD_PHASE_KEYS:
            return PylontechLoadPhaseSensor
        if getattr(description, "state_class", None) == SensorStateClass.TOTAL_INCREASING:
            return PylontechTotalSensor
        return PylontechSensor

    entities = [
        sensor_class(description)(coordinator, description, entry)
        for description in descriptions
    ]
    entities += [
        PylontechPeriodEnergySensor(coordinator, counter, period, entry)
        for counter in PERIOD_COUNTERS
        for period in ("today", "this_month")
    ]
    entities.append(
        PylontechFirmwareStateSensor(coordinator, FIRMWARE_UPDATE_STATE_SENSOR, entry)
    )
    entities.append(PylontechGridModeSensor(coordinator, GRID_MODE_SENSOR, entry))
    if getattr(coordinator, "bms_cell_voltages_enabled", False):
        entities.append(
            PylontechCellSensor(
                coordinator, BMS_CELL_VOLTAGES_SENSOR, entry,
                cells_key="bms_cell_voltages", spread_scale=1000,
            )
        )
    if getattr(coordinator, "bms_cell_temperatures_enabled", False):
        entities.append(
            PylontechCellSensor(
                coordinator, BMS_CELL_TEMPERATURES_SENSOR, entry,
                cells_key="bms_cell_temperatures", spread_scale=1,
            )
        )
    entities += [
        PylontechIdentitySensor(coordinator, description, entry)
        for description in IDENTITY_SENSOR_TYPES
    ]
    entities += [
        PylontechGridProfileSensor(coordinator, GRID_PROFILE_SENSOR, entry),
        PylontechExceptionCodesSensor(coordinator, EXCEPTION_CODES_SENSOR, entry),
        PylontechClockSensor(coordinator, CLOCK_DRIFT_SENSOR, entry),
    ]
    entities += [
        PylontechIssueSensor(coordinator, description, entry)
        for description in ISSUE_SENSOR_TYPES
    ]

    async_add_entities(entities)


class PylontechSensor(CoordinatorEntity, SensorEntity):
    """Representation of a Pylontech Force H3X sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator,
        description: SensorEntityDescription,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self.entity_description = description
        
        # Unique ID in the entity registry
        self._attr_unique_id = f"{DOMAIN}_{unique_id_base(entry)}_{description.key}"

        # Groups all sensors under one device in Home Assistant
        self._attr_device_info = device_info(coordinator, entry)

    @property
    def native_value(self):
        """Return the state of the sensor."""
        # Value from the data dictionary built in coordinator.py
        return self.coordinator.data.get(self.entity_description.key)


# A total_increasing counter may come back a little lower (float32 noise, or
# EPS output energy drifting down while the EPS output is not used). The
# validator keeps the last value while running, but right after a restart it
# does not know the value Home Assistant recorded before. Lower values within
# 10 % hold the last value; a larger drop (a reset) passes through. Same 10 %
# as the validator and Home Assistant's own reset detection.
TOTAL_RESET_RATIO = 0.9


def small_dip(previous, current) -> bool:
    """True when current is below previous, but by less than a reset."""
    if not (isinstance(previous, (int, float)) and isinstance(current, (int, float))):
        return False
    return TOTAL_RESET_RATIO * previous <= current < previous


class PylontechTotalSensor(PylontechSensor, RestoreSensor):
    """Total-increasing counter that never shows a small dip.

    The last value is restored at startup, so a value just below the one
    Home Assistant recorded before the restart is held as well.
    """

    _last_total = None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_sensor_data()
        try:
            value = float(getattr(last, "native_value", None))
        except (TypeError, ValueError):
            return  # nothing restored (first start) or not a number
        if math.isfinite(value):
            self._last_total = value

    @property
    def native_value(self):
        value = (self.coordinator.data or {}).get(self.entity_description.key)
        if value is None:
            return None
        if small_dip(self._last_total, value):
            return self._last_total
        self._last_total = value
        return value


class PylontechPeriodEnergySensor(PylontechSensor):
    """Energy of one lifetime counter since the start of the day or month."""

    def __init__(self, coordinator, counter: str, period: str, entry) -> None:
        name, icon = PERIOD_COUNTER_NAMES[counter]
        super().__init__(
            coordinator,
            SensorEntityDescription(
                key=f"{PERIOD_COUNTERS[counter]}_{period}",
                name=f"{name} {'Today' if period == 'today' else 'This Month'}",
                icon=icon,
                native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                device_class=SensorDeviceClass.ENERGY,
                # total with last_reset: a new period can never be mistaken
                # for a dip, also when the previous one ended near zero.
                state_class=SensorStateClass.TOTAL,
                suggested_display_precision=2,
            ),
            entry,
        )
        self._counter = counter
        self._period = period

    @property
    def last_reset(self):
        """Moment from which this period is counted."""
        return self.coordinator.period_energy.since(self._counter, self._period)


class PylontechLoadPhaseSensor(PylontechSensor):
    """Load power per phase, with how it was obtained as attribute.

    calculated: single-phase; active AC power of the H3X plus grid power.
    estimated: three-phase; the active AC total is split over the phases in
    proportion to voltage x current (no active power register per phase).
    """

    @property
    def extra_state_attributes(self):
        method = (self.coordinator.data or {}).get("phase_power_method")
        return {"measurement_method": method} if method else {}


class PylontechFirmwareStateSensor(PylontechSensor):
    """Firmware update state (30152) as text, raw value as attribute."""

    _map = FIRMWARE_UPDATE_STATE_MAP

    @property
    def _raw(self):
        return (self.coordinator.data or {}).get(self.entity_description.key)

    @property
    def native_value(self):
        raw = self._raw
        if raw is None:
            return None
        return self._map.get(raw, f"Unknown ({raw})")

    @property
    def extra_state_attributes(self):
        return {"code": self._raw}


class PylontechGridModeSensor(PylontechFirmwareStateSensor):
    """Grid mode (30160) as text: Grid-tied or Backup; raw value as attribute."""

    _map = GRID_MODE_MAP


class PylontechIdentitySensor(PylontechSensor):
    """Static device information (re-read hourly to catch firmware updates)."""

    @property
    def native_value(self):
        return getattr(self.coordinator, "device_identity", {}).get(
            self.entity_description.key
        )

    @property
    def available(self) -> bool:
        return self.native_value is not None


class PylontechGridProfileSensor(PylontechSensor):
    """Grid standard as state; protection and power settings as attributes."""

    @property
    def _settings(self):
        prefix = GRID_PROFILE_PREFIX
        return {
            key[len(prefix):]: value
            for key, value in (self.coordinator.data or {}).items()
            if key.startswith(prefix)
        }

    @property
    def native_value(self):
        code = getattr(self.coordinator, "device_identity", {}).get("pcs_safety_type")
        if code is None:
            return "unknown standard" if self._settings else None
        return GRID_STANDARDS.get(code, f"standard {code}")

    @property
    def available(self) -> bool:
        return self.native_value is not None

    @property
    def extra_state_attributes(self):
        attributes = self._settings
        code = getattr(self.coordinator, "device_identity", {}).get("pcs_safety_type")
        if code is not None:
            attributes["standard_number"] = code
        return attributes


class PylontechExceptionCodesSensor(PylontechSensor):
    """Distinct exception codes in the history; all ten with names as attributes."""

    @property
    def _codes(self):
        return (self.coordinator.data or {}).get("exception_codes")

    @property
    def native_value(self):
        codes = self._codes
        if codes is None:
            return None
        seen = list(dict.fromkeys(c for c in codes if c))
        return ", ".join(str(c) for c in seen) if seen else "none"

    @property
    def available(self) -> bool:
        return self._codes is not None

    @property
    def extra_state_attributes(self):
        codes = self._codes
        if codes is None:
            return {}
        return {
            "codes": list(codes),
            "names": [
                EXCEPTION_CODE_NAMES.get(c, f"code {c}") if c else None for c in codes
            ],
        }


class PylontechClockSensor(PylontechSensor):
    """Inverter clock minus Home Assistant time, inverter time as attribute."""

    @property
    def extra_state_attributes(self):
        clock = (self.coordinator.data or {}).get("inverter_clock")
        return {"inverter_clock": clock} if clock else {}


class PylontechIssueSensor(PylontechSensor):
    """Active faults or warnings as readable text, raw bits as attributes."""

    @property
    def _bits(self):
        return combined_bits(self.coordinator.data or {}, self.entity_description.key)

    @property
    def _names(self):
        return PCS_FAULTS if self.entity_description.key == "fault_bits" else PCS_WARNINGS

    @property
    def native_value(self):
        bits = self._bits
        if bits is None:
            return None
        return issues_state(active_issues(bits, self._names))

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data or {}
        bits = self._bits
        code_key = "fault_code" if self.entity_description.key == "fault_bits" else "warning_code"
        return {
            "active_issues": active_issues(bits, self._names) if bits is not None else [],
            "raw_bits": bits,
            "code": data.get(code_key),
        }


class PylontechCellSensor(PylontechSensor):
    """Average of all cells; every cell, min/max and spread as attributes.

    The full cell list is not written to the recorder (96 values per state
    change); min, max, which cell and the spread are, as small numbers.
    Cells are numbered from 1, as in the Pylontech Research library; compare
    max_cell/min_cell with the 0x1100 cell index sensors to confirm the base.
    """

    _unrecorded_attributes = frozenset({"cells"})

    def __init__(self, coordinator, description, entry, *, cells_key, spread_scale):
        super().__init__(coordinator, description, entry)
        self._cells_key = cells_key
        self._spread_scale = spread_scale  # V -> mV for voltages

    @property
    def extra_state_attributes(self):
        cells = (self.coordinator.data or {}).get(self._cells_key)
        if not cells:
            return {}
        low, high = min(cells), max(cells)
        return {
            "min": low,
            "min_cell": cells.index(low) + 1,
            "max": high,
            "max_cell": cells.index(high) + 1,
            "spread": round((high - low) * self._spread_scale, 1),
            "cells": list(cells),
        }
