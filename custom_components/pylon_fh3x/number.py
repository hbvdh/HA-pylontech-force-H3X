"""Number platform for Pylontech Force H3X."""
from dataclasses import dataclass

from homeassistant.components.number import (
    NumberEntity,
    NumberEntityDescription,
    NumberMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .device import device_info, unique_id_base
from .const import DOMAIN
from .schedules import SCHEDULE_NUMBERS

@dataclass
class PylontechNumberEntityDescription(NumberEntityDescription):
    
    register_address: int = 0
    slave_id: int = 2
    scale: float = 1.0 
    is_32bit: bool = False


NUMBER_TYPES: tuple[PylontechNumberEntityDescription, ...] = (
    PylontechNumberEntityDescription(
        key="charge_discharge_power",
        name="Charge/Discharge Power Ref",
        icon="mdi:swap-vertical-bold",
        native_unit_of_measurement=PERCENTAGE,
        register_address=40901, 
        slave_id=2,
        native_min_value=-100.0, # -100% (max charge)
        native_max_value=100.0,  # +100% (max discharge)
        native_step=1,
        scale=0.1, # Modbus 1000 * 0.1 = 100.0%
        mode=NumberMode.BOX, 
    ),
    PylontechNumberEntityDescription(
        key="charge_limit_soc",
        name="Charge Limit SOC",
        icon="mdi:battery-arrow-up",
        native_unit_of_measurement=PERCENTAGE,
        register_address=40902, 
        slave_id=2,
        native_min_value=50,    
        native_max_value=100,
        native_step=1,
        mode=NumberMode.SLIDER,
    ),
    PylontechNumberEntityDescription(
        key="discharge_limit_soc",
        name="Discharge Limit SOC (EPS)",
        icon="mdi:battery-arrow-down",
        native_unit_of_measurement=PERCENTAGE,
        register_address=40903, 
        slave_id=2,
        native_min_value=5,     
        native_max_value=100,
        native_step=1,
        mode=NumberMode.SLIDER,
    ),
    PylontechNumberEntityDescription(
        key="meter_export_power_max",
        name="Meter max Power (Export)",
        icon="mdi:transmission-tower-export",
        native_unit_of_measurement="W",
        device_class=None,

        native_min_value=-20000,
        native_max_value=-1,
        native_step=100,
        register_address=40401,
        is_32bit=True,
        slave_id=2,
    ),
)

@dataclass
class SchedulePowerEntityDescription(NumberEntityDescription):
    """Describe the power of one schedule."""
    schedule: int = 1


# Off by default: only useful for editing schedules from Home Assistant.
SCHEDULE_POWER_TYPES = tuple(
    SchedulePowerEntityDescription(
        key=f"period_{number}_power",
        name=f"Period {number} Power",
        icon="mdi:lightning-bolt",
        native_unit_of_measurement=PERCENTAGE,
        native_min_value=0,
        native_max_value=100,
        native_step=1,
        mode=NumberMode.SLIDER,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        schedule=number,
    )
    for number in SCHEDULE_NUMBERS
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Pylontech number based on a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    entities = [
        PylontechNumber(coordinator, description, entry)
        for description in NUMBER_TYPES
    ]
    entities += [
        SchedulePower(coordinator, description, entry)
        for description in SCHEDULE_POWER_TYPES
    ]

    async_add_entities(entities)


class PylontechNumber(CoordinatorEntity, NumberEntity):
    """Representation of a Pylontech number input."""

    _attr_has_entity_name = True
    entity_description: PylontechNumberEntityDescription

    def __init__(
        self,
        coordinator,
        description: PylontechNumberEntityDescription,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the number."""
        super().__init__(coordinator)
        self.entity_description = description
        
        self._attr_unique_id = f"{DOMAIN}_{unique_id_base(entry)}_{description.key}"
        self._attr_device_info = device_info(coordinator, entry)

    @property
    def native_value(self) -> float | None:
        """Return the current value with its Modbus scale applied."""
        raw_value = self.coordinator.data.get(self.entity_description.key)
        if raw_value is not None:
            # Avoid floating-point artifacts such as 99.90000001 in the UI.
            return round(raw_value * self.entity_description.scale, 1)
        return None

    async def async_set_native_value(self, value: float) -> None:
        """Write a value selected in Home Assistant to the inverter."""
        raw_value = int(round(value / self.entity_description.scale))
        

        if getattr(self.entity_description, "is_32bit", False):
            success = await self.coordinator.async_write_register_32bit(
                address=self.entity_description.register_address,
                value=raw_value,
                slave=self.entity_description.slave_id
            )
        else:
            success = await self.coordinator.async_write_register(
                address=self.entity_description.register_address,
                value=raw_value,
                slave=self.entity_description.slave_id
            )

        # A write that was not confirmed must not look successful to the
        # caller (UI, automation, Predbat): raise instead of doing nothing.
        if not success:
            raise HomeAssistantError(
                self.coordinator.write_failure_message(
                    f"The H3X did not confirm the new value for "
                    f"'{self.entity_description.name}' (register "
                    f"{self.entity_description.register_address}). The setting may "
                    "not have been applied; see the Home Assistant log."
                )
            )
        self.coordinator.data[self.entity_description.key] = raw_value
        self.async_write_ha_state()


class SchedulePower(CoordinatorEntity, NumberEntity):
    """Power of a charge/discharge schedule, in percent of rated power."""

    _attr_has_entity_name = True
    entity_description: SchedulePowerEntityDescription

    def __init__(self, coordinator, description, entry: ConfigEntry) -> None:
        """Initialize the schedule power."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{DOMAIN}_{unique_id_base(entry)}_{description.key}"
        self._attr_device_info = device_info(coordinator, entry)

    @property
    def native_value(self) -> float | None:
        """The power as last read from the H3X."""
        return (self.coordinator.data or {}).get(self.entity_description.key)

    async def async_set_native_value(self, value: float) -> None:
        """Write a new power."""
        error = await self.coordinator.async_write_schedule(
            self.entity_description.schedule, "power", value
        )
        if error:
            raise HomeAssistantError(error)
        self.coordinator.async_update_listeners()
