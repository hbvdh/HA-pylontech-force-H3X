"""Time platform for Pylontech Force H3X: start and end of the schedules."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import time

from homeassistant.components.time import TimeEntity, TimeEntityDescription
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .device import device_info, unique_id_base
from .schedules import SCHEDULE_NUMBERS


@dataclass
class ScheduleTimeEntityDescription(TimeEntityDescription):
    """Describe the start or end time of one schedule."""

    schedule: int = 1
    field: str = "start"


# Off by default: only useful for editing schedules from Home Assistant.
TIME_TYPES = tuple(
    ScheduleTimeEntityDescription(
        key=f"period_{number}_{field}",
        name=f"Period {number} {field.capitalize()}",
        icon=icon,
        entity_category=EntityCategory.CONFIG,
        entity_registry_enabled_default=False,
        schedule=number,
        field=field,
    )
    for number in SCHEDULE_NUMBERS
    for field, icon in (("start", "mdi:clock-start"), ("end", "mdi:clock-end"))
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the schedule times."""
    coordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [ScheduleTime(coordinator, description, entry) for description in TIME_TYPES]
    )


class ScheduleTime(CoordinatorEntity, TimeEntity):
    """Start or end time of a charge/discharge schedule."""

    _attr_has_entity_name = True
    entity_description: ScheduleTimeEntityDescription

    def __init__(self, coordinator, description, entry: ConfigEntry) -> None:
        """Initialize the time entity."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{DOMAIN}_{unique_id_base(entry)}_{description.key}"
        self._attr_device_info = device_info(coordinator, entry)

    @property
    def native_value(self) -> time | None:
        """The time as last read from the H3X."""
        value = (self.coordinator.data or {}).get(self.entity_description.key)
        return None if value is None else time.fromisoformat(value)

    async def async_set_value(self, value: time) -> None:
        """Write a new time; the H3X works in whole minutes."""
        error = await self.coordinator.async_write_schedule(
            self.entity_description.schedule, self.entity_description.field, value
        )
        if error:
            raise HomeAssistantError(error)
        self.coordinator.async_update_listeners()
