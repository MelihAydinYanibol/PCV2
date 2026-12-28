"""PCV2 TV: who is watching, sign-ins and the kids' time left."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import Pcv2Coordinator

PLATFORMS = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    entry.runtime_data = Pcv2Coordinator(hass, entry)
    await entry.runtime_data.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(hass: HomeAssistant, entry: ConfigEntry, device) -> bool:
    """A TV or kid may be deleted once PCV2 no longer knows it."""
    data = entry.runtime_data.data
    known = {f"tv_{name}" for name in data["tvs"]} | {f"kid_{name}" for name in data["kids"]}
    return not any(key.removeprefix(f"{entry.entry_id}_") in known for _, key in device.identifiers)
