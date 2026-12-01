"""Binary sensor platform for Pylontech Force H3X (inverter problem, EPS)."""
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.const import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .alarms import PCS_FAULTS, active_issues, combined_bits
from .const import DOMAIN
from .device import device_info, unique_id_base


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the inverter problem and EPS enabled binary sensors."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    entities = [
        PylontechProblemSensor(coordinator, entry),
        PylontechEpsEnabledSensor(coordinator, entry),
        *(
            PylontechMaskSensor(coordinator, entry, key, name, icon)
            for key, name, icon in MASK_SENSORS
        ),
    ]
    if getattr(coordinator, "bms_system_enabled", False):
        entities.append(PylontechBmsAlarmSensor(coordinator, entry))
    async_add_entities(entities)


class PylontechProblemSensor(CoordinatorEntity, BinarySensorEntity):
    """On when the inverter reports a fault code or fault bits."""

    _attr_has_entity_name = True
    _attr_name = "Inverter Problem"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{DOMAIN}_{unique_id_base(entry)}_inverter_problem"
        self._attr_device_info = device_info(coordinator, entry)

    @property
    def is_on(self) -> bool | None:
        data = self.coordinator.data or {}
        code = data.get("fault_code")
        bits = combined_bits(data, "fault_bits")
        if code is None and bits is None:
            return None
        return bool(code) or bool(bits)

    @property
    def extra_state_attributes(self):
        data = self.coordinator.data or {}
        bits = combined_bits(data, "fault_bits")
        return {
            "fault_code": data.get("fault_code"),
            "active_faults": active_issues(bits, PCS_FAULTS) if bits is not None else [],
        }


class PylontechEpsEnabledSensor(CoordinatorEntity, BinarySensorEntity):
    """EPS (backup) output enabled in the inverter settings (40904, read-only)."""

    _attr_has_entity_name = True
    _attr_name = "EPS Enabled"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:power-plug-battery"

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{DOMAIN}_{unique_id_base(entry)}_eps_enabled"
        self._attr_device_info = device_info(coordinator, entry)

    @property
    def is_on(self) -> bool | None:
        value = (self.coordinator.data or {}).get("eps_enable")
        return None if value is None else bool(value)


# 30166-30168, in the battery block read every poll. The bit meanings are not
# documented, so the sensor is on when the mask is not 0 and shows the raw
# mask. Seen: charge mask 0x00AA with a full battery (charging not possible).
MASK_SENSORS = (
    ("charge_forbidden_mask", "Charge Forbidden", "mdi:battery-off-outline"),
    ("discharge_forbidden_mask", "Discharge Forbidden", "mdi:battery-remove-outline"),
    ("forced_charge_request", "Forced Charge Request", "mdi:battery-charging-high"),
)


class PylontechMaskSensor(CoordinatorEntity, BinarySensorEntity):
    """On when a battery control mask is not 0; raw mask as attribute."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator, entry: ConfigEntry, key, name, icon) -> None:
        super().__init__(coordinator)
        self._key = key
        self._attr_name = name
        self._attr_icon = icon
        self._attr_unique_id = f"{DOMAIN}_{unique_id_base(entry)}_{key}"
        self._attr_device_info = device_info(coordinator, entry)

    @property
    def is_on(self) -> bool | None:
        value = (self.coordinator.data or {}).get(self._key)
        return None if value is None else bool(value)

    @property
    def extra_state_attributes(self):
        value = (self.coordinator.data or {}).get(self._key)
        if value is None:
            return {}
        return {"raw": value, "hex": f"0x{value:04X}", "bits": f"{value:016b}"}


BMS_ALARM_KEYS = (
    "bms_protection_status",
    "bms_alarm_status_1",
    "bms_alarm_status_2",
    "bms_error_code_1",
    "bms_error_code_2",
)


class PylontechBmsAlarmSensor(CoordinatorEntity, BinarySensorEntity):
    """BMS protection, alarm or error active (0x1100 block)."""

    _attr_has_entity_name = True
    _attr_name = "BMS Alarm"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{DOMAIN}_{unique_id_base(entry)}_bms_alarm"
        self._attr_device_info = device_info(coordinator, entry)

    @property
    def _codes(self) -> dict:
        data = self.coordinator.data or {}
        return {key: data.get(key) for key in BMS_ALARM_KEYS}

    @property
    def is_on(self) -> bool | None:
        codes = self._codes
        if any(value is None for value in codes.values()):
            return None
        return any(codes.values())

    @property
    def extra_state_attributes(self):
        return self._codes
