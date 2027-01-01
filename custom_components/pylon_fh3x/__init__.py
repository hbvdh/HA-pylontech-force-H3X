"""The Pylontech Force H3X integration."""
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import (
    DOMAIN,
    CONF_HOST,
    CONF_PORT,
    CONF_BATTERY_DETAILS,
    CONF_SERIAL,
    DEFAULT_BATTERY_DETAILS,
)
from .coordinator import PylontechCoordinator

_LOGGER = logging.getLogger(__name__)

# Start values of the energy per day and month.
PERIOD_STORE_VERSION = 1
PERIOD_SAVE_DELAY_S = 1

PLATFORMS: list[Platform] = [
    Platform.SENSOR, Platform.BINARY_SENSOR, Platform.NUMBER, Platform.SELECT, Platform.SWITCH,
    Platform.TIME,
]


def _period_store(hass: HomeAssistant, entry: ConfigEntry) -> Store:
    return Store(hass, PERIOD_STORE_VERSION, f"{DOMAIN}.period_energy.{entry.entry_id}")


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Pylontech Force H3X from a config entry."""
    hass.data.setdefault(DOMAIN, {})

    # Read the Modbus endpoint stored by the config flow.
    host = entry.data[CONF_HOST]
    port = entry.data[CONF_PORT]

    # Initialize the shared coordinator used by all entity platforms.
    battery_details = entry.options.get(
        CONF_BATTERY_DETAILS, DEFAULT_BATTERY_DETAILS
    )
    coordinator = PylontechCoordinator(hass, host, port, battery_details)
    # Lets the coordinator update the device registry (firmware, model).
    coordinator.config_entry_ref = entry
    # Serial number learned earlier; checked against the device that answers.
    coordinator.identity_guard.expected = entry.data.get(CONF_SERIAL)
    # Energy per day and month: start values from before the restart. A file
    # that cannot be read must not keep the integration from starting.
    period_store = _period_store(hass, entry)
    try:
        coordinator.period_energy.load(await period_store.async_load())
    except Exception:
        _LOGGER.exception("Could not read the stored energy per day and month")
    coordinator.save_period_energy = lambda: period_store.async_delay_save(
        coordinator.period_energy.dump, PERIOD_SAVE_DELAY_S
    )
    # Keep the last warnings for the diagnostics download while loaded,
    # including those of the first refresh.
    package_logger = logging.getLogger(__package__)
    package_logger.addHandler(coordinator.recent_warnings)

    try:
        await coordinator.async_config_entry_first_refresh()
    except BaseException:
        package_logger.removeHandler(coordinator.recent_warnings)
        # Setup failed or was cancelled: Home Assistant retries with a new
        # coordinator, so this connection must not stay open in the meantime.
        coordinator.close_client()
        raise

    
    hass.data[DOMAIN][entry.entry_id] = coordinator
    entry.async_on_unload(
        lambda: package_logger.removeHandler(coordinator.recent_warnings)
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    # Reload when the options (Configure) change.
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    # While the integration was (re)loading nothing listened for changes: if
    # the option was changed in that window, pick it up with one more reload.
    if coordinator.battery_details != entry.options.get(
        CONF_BATTERY_DETAILS, DEFAULT_BATTERY_DETAILS
    ):
        hass.config_entries.async_schedule_reload(entry.entry_id)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        
        coordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_close()

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the stored start values together with the config entry."""
    await _period_store(hass, entry).async_remove()


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the integration after the options were changed."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None and coordinator.battery_details == entry.options.get(
        CONF_BATTERY_DETAILS, DEFAULT_BATTERY_DETAILS
    ):
        # Not an options change (e.g. the serial number was stored, or
        # Reconfigure, which reloads by itself): nothing to do here.
        return
    await hass.config_entries.async_reload(entry.entry_id)
