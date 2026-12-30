"""Switch platform for Pylontech Force H3X."""
from dataclasses import dataclass

from homeassistant.components.switch import SwitchEntity, SwitchEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .device import device_info, unique_id_base
from .const import DOMAIN
from .schedules import SCHEDULE_NUMBERS, SCHEDULE_WEEKDAYS

@dataclass
class PylontechSwitchEntityDescription(SwitchEntityDescription):
    """Describe a writable Pylontech switch entity."""
    register_address: int = 0
    slave_id: int = 2
    # Schedule number (1-4) for the on/off switch of a schedule.
    schedule: int | None = None


@dataclass
class ScheduleDaySwitchEntityDescription(SwitchEntityDescription):
    """Describe the switch for one weekday of one schedule."""
    schedule: int = 1
    day: str = "mon"


SWITCH_TYPES: tuple[PylontechSwitchEntityDescription, ...] = (
    PylontechSwitchEntityDescription(
        key="heat_pump",
        name="Heat Pump",
        icon="mdi:heat-pump",
        register_address=40848,
        slave_id=2,
    ),
    PylontechSwitchEntityDescription(
        key="period_1",
        name="Period 1",
        icon="mdi:calendar-clock",
        register_address=40908,
        slave_id=2,
        schedule=1,
    ),
    PylontechSwitchEntityDescription(
        key="period_2",
        name="Period 2",
        icon="mdi:calendar-clock",
        register_address=40914,
        slave_id=2,
        schedule=2,
    ),
    PylontechSwitchEntityDescription(
        key="period_3",
        name="Period 3",
        icon="mdi:calendar-clock",
        register_address=40920,
        slave_id=2,
        schedule=3,
    ),
    PylontechSwitchEntityDescription(
        key="period_4",
        name="Period 4",
        icon="mdi:calendar-clock",
        register_address=40926,
        slave_id=2,
        schedule=4,
    ),
)

WEEKDAY_NAMES = {
    "mon": "Monday", "tue": "Tuesday", "wed": "Wednesday", "thu": "Thursday",
    "fri": "Friday", "sat": "Saturday", "sun": "Sunday",
}

# Off by default: only useful for editing schedules from Home Assistant.
SCHEDULE_DAY_TYPES = tuple(
    ScheduleDaySwitchEntityDescription(
        key=f"period_{number}_{day}",
        name=f"Period {number} {WEEKDAY_NAMES[day]}",
        icon="mdi:calendar-week",
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        schedule=number,
        day=day,
    )
    for number in SCHEDULE_NUMBERS
    for day in SCHEDULE_WEEKDAYS
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Pylontech switch based on a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]

    entities = [
        PylontechSwitch(coordinator, description, entry)
        for description in SWITCH_TYPES
    ]
    entities += [
        ScheduleDaySwitch(coordinator, description, entry)
        for description in SCHEDULE_DAY_TYPES
    ]

    async_add_entities(entities)


class PylontechSwitch(CoordinatorEntity, SwitchEntity):
    """Representation of a Pylontech switch."""

    _attr_has_entity_name = True
    entity_description: PylontechSwitchEntityDescription

    def __init__(
        self,
        coordinator,
        description: PylontechSwitchEntityDescription,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self.entity_description = description
        
        self._attr_unique_id = f"{DOMAIN}_{unique_id_base(entry)}_{description.key}"
        self._attr_device_info = device_info(coordinator, entry)

    @property
    def extra_state_attributes(self) -> dict | None:
        """Content of a charge/discharge schedule, read every few minutes."""
        key = self.entity_description.key
        if self.entity_description.schedule is None:
            return None
        data = self.coordinator.data or {}
        attributes = {
            name: data.get(f"{key}_{field}")
            for name, field in (
                ("start", "start"),
                ("end", "end"),
                ("mode", "mode"),
                ("power_percent", "power"),
                ("weekdays", "weekdays"),
            )
        }
        return attributes if any(v is not None for v in attributes.values()) else None

    @property
    def is_on(self) -> bool | None:
        """Return true if the switch is on."""
        value = self.coordinator.data.get(self.entity_description.key)
        if value is None:
            return None
        return value == 1

    async def _async_switch_schedule(self, on: bool) -> None:
        """Switch a schedule on or off; refused when it would overlap."""
        error = await self.coordinator.async_write_schedule(
            self.entity_description.schedule, "enabled", on
        )
        if error:
            raise HomeAssistantError(error)
        self.coordinator.async_update_listeners()

    async def async_turn_on(self, **kwargs) -> None:
        """Enable the associated inverter setting."""
        if self.entity_description.schedule is not None:
            await self._async_switch_schedule(True)
            return
        success = await self.coordinator.async_write_register(
            address=self.entity_description.register_address,
            value=1,
            slave=self.entity_description.slave_id
        )
        if not success:
            raise HomeAssistantError(
                self.coordinator.write_failure_message(
                    f"The H3X did not confirm the new value for "
                    f"'{self.entity_description.name}' (register "
                    f"{self.entity_description.register_address}). The setting may "
                    "not have been applied; see the Home Assistant log."
                )
            )
        self.coordinator.data[self.entity_description.key] = 1
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        """Disable the associated inverter setting."""
        if self.entity_description.schedule is not None:
            await self._async_switch_schedule(False)
            return
        success = await self.coordinator.async_write_register(
            address=self.entity_description.register_address,
            value=0,
            slave=self.entity_description.slave_id
        )
        if not success:
            raise HomeAssistantError(
                self.coordinator.write_failure_message(
                    f"The H3X did not confirm the new value for "
                    f"'{self.entity_description.name}' (register "
                    f"{self.entity_description.register_address}). The setting may "
                    "not have been applied; see the Home Assistant log."
                )
            )
        self.coordinator.data[self.entity_description.key] = 0
        self.async_write_ha_state()


class ScheduleDaySwitch(CoordinatorEntity, SwitchEntity):
    """One weekday on which a charge/discharge schedule is active."""

    _attr_has_entity_name = True
    entity_description: ScheduleDaySwitchEntityDescription

    def __init__(self, coordinator, description, entry: ConfigEntry) -> None:
        """Initialize the weekday switch."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{DOMAIN}_{unique_id_base(entry)}_{description.key}"
        self._attr_device_info = device_info(coordinator, entry)

    @property
    def is_on(self) -> bool | None:
        """True when the schedule is active on this day."""
        days = (self.coordinator.data or {}).get(
            f"period_{self.entity_description.schedule}_weekdays"
        )
        return None if days is None else self.entity_description.day in days

    async def _async_set_day(self, on: bool) -> None:
        error = await self.coordinator.async_write_schedule(
            self.entity_description.schedule,
            "weekdays",
            (self.entity_description.day, on),
        )
        if error:
            raise HomeAssistantError(error)
        self.coordinator.async_update_listeners()

    async def async_turn_on(self, **kwargs) -> None:
        """Add this day to the schedule."""
        await self._async_set_day(True)

    async def async_turn_off(self, **kwargs) -> None:
        """Remove this day from the schedule."""
        await self._async_set_day(False)
