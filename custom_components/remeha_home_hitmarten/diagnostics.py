"""Config-entry diagnostics for Remeha Home."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .const import DOMAIN


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, str | int | bool | None]:
    """Return only version, poll state, and aggregate counts from cached data."""
    integration = await async_get_integration(hass, DOMAIN)
    entry_runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    coordinator = entry_runtime.get("coordinator")
    appliances = coordinator.data["appliances"] if coordinator and coordinator.data else ()

    return {
        "integration_version": integration.manifest["version"],
        "last_update_success": coordinator.last_update_success if coordinator else None,
        "appliance_count": len(appliances),
        "climate_zone_count": sum(len(appliance["climateZones"]) for appliance in appliances),
        "hot_water_zone_count": sum(
            len(appliance["hotWaterZones"]) for appliance in appliances
        ),
    }
