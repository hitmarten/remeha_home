"""Platform for switch integration."""

from __future__ import annotations
import logging
from math import ceil


from homeassistant.components.switch import (
    SwitchDeviceClass,
    SwitchEntity,
    SwitchEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import homeassistant.util.dt as dt_util

from .api import RemehaHomeAPI
from .const import DOMAIN
from .coordinator import RemehaHomeUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the Remeha Home switch entities from a config entry."""
    api = hass.data[DOMAIN][entry.entry_id]["api"]
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    entities = []
    added_preheat: set[str] = set()
    for appliance in coordinator.data["appliances"]:
        for climate_zone in appliance["climateZones"]:
            climate_zone_id = climate_zone["climateZoneId"]

            entities.append(
                RemehaHomeFireplaceModeSwitch(api, coordinator, climate_zone_id)
            )

        for hot_water_zone in appliance["hotWaterZones"]:
            if hot_water_zone.get("capabilityBoostMode"):
                entities.append(
                    RemehaHomeBoostSwitch(
                        api, coordinator, hot_water_zone["hotWaterZoneId"]
                    )
                )

    async_add_entities(entities)

    @callback
    def _add_preheat_switches() -> None:
        new_switches = []
        for appliance in (coordinator.data or {}).get("appliances", []):
            if not appliance.get("capabilityPreHeat"):
                continue
            appliance_id = appliance["applianceId"]
            for climate_zone in appliance["climateZones"]:
                zone_id = climate_zone["climateZoneId"]
                preheat = climate_zone.get("preHeat")
                if (
                    zone_id not in added_preheat
                    and isinstance(preheat, dict)
                    and isinstance(preheat.get("enabled"), bool)
                ):
                    added_preheat.add(zone_id)
                    new_switches.append(
                        RemehaHomePreheatSwitch(api, coordinator, appliance_id, zone_id)
                    )
        if new_switches:
            async_add_entities(new_switches)

    _add_preheat_switches()
    entry.async_on_unload(coordinator.async_add_listener(_add_preheat_switches))


class RemehaHomeSwitch(CoordinatorEntity, SwitchEntity):
    """Representation of a switch."""

    _attr_has_entity_name = True

    def __init__(
        self,
        api: RemehaHomeAPI,
        coordinator: RemehaHomeUpdateCoordinator,
        zone_id: str,
        entity_description: SwitchEntityDescription,
    ) -> None:
        """Create a Remeha Home switch entity."""
        super().__init__(coordinator)
        self.api = api
        self.zone_id = zone_id
        self.entity_description = entity_description

        self._attr_unique_id = "_".join(
            [DOMAIN, self.zone_id, entity_description.key]
        )

    @property
    def _data(self):
        """Return the zone data for this switch."""
        return self.coordinator.get_by_id(self.zone_id)

    @property
    def is_on(self) -> bool:
        """Return the state of this switch."""
        return self._data[self.entity_description.key]

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this device."""
        return self.coordinator.get_device_info(self.zone_id)


class RemehaHomeFireplaceModeSwitch(RemehaHomeSwitch):
    """Representation of a fireplace mode switch."""

    def __init__(
        self,
        api: RemehaHomeAPI,
        coordinator: RemehaHomeUpdateCoordinator,
        climate_zone_id: str,
    ) -> None:
        """Create a Remeha Home fireplace mode switch entity."""
        super().__init__(
            api,
            coordinator,
            climate_zone_id,
            SwitchEntityDescription(
                key="firePlaceModeActive",
                name="Fireplace Mode",
                device_class=SwitchDeviceClass.SWITCH,
            ),
        )

    @property
    def icon(self):
        """Return the icon for this switch."""
        if self.is_on:
            return "mdi:fireplace"
        return "mdi:fireplace-off"

    async def async_turn_on(self, **kwargs):
        """Turn the entity on."""
        _LOGGER.debug("Enable fireplace mode")
        await self.api.async_set_fireplace_mode(self.zone_id, True)
        await self.coordinator.async_request_refresh()

    async def async_turn_off(self, **kwargs):
        """Turn the entity off."""
        _LOGGER.debug("Disable fireplace mode")
        await self.api.async_set_fireplace_mode(self.zone_id, False)
        await self.coordinator.async_request_refresh()


class RemehaHomeBoostSwitch(RemehaHomeSwitch):
    """Start or stop a hot water boost, which Remeha times."""

    _attr_icon = "mdi:water-boiler"

    def __init__(
        self,
        api: RemehaHomeAPI,
        coordinator: RemehaHomeUpdateCoordinator,
        hot_water_zone_id: str,
    ) -> None:
        """Create a Remeha Home hot water boost switch entity."""
        super().__init__(
            api,
            coordinator,
            hot_water_zone_id,
            SwitchEntityDescription(key="boost", name="Boost"),
        )

    @property
    def is_on(self) -> bool:
        """Return whether the zone is boosting."""
        return self._data["dhwZoneMode"] == "Boost"

    @property
    def extra_state_attributes(self) -> dict[str, int] | None:
        """Return the remaining time of a running boost, if reported."""
        end = dt_util.parse_datetime(self._data.get("boostModeEndTime") or "")
        if not self.is_on or end is None:
            return None
        seconds = (end - dt_util.utcnow()).total_seconds()
        # An unset end time is reported as a date in the year 1.
        return {"remaining_minutes": ceil(seconds / 60)} if seconds > 0 else None

    async def async_turn_on(self, **kwargs):
        """Start a boost, which Remeha only accepts while following the schedule."""
        async with self.coordinator.hot_water_locks[self.zone_id]:
            self.coordinator.require_hot_water_mode(self.zone_id)
            if self.is_on:
                return
            if self._data["dhwZoneMode"] != "Scheduling":
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="boost_requires_schedule"
                )
            await self.api.async_set_hot_water_mode(self.zone_id, "boost")
            # Skip the refresh cooldown so an immediate stop sees the running boost.
            await self.coordinator.async_refresh()

    async def async_turn_off(self, **kwargs):
        """Stop a running boost and resume the schedule."""
        async with self.coordinator.hot_water_locks[self.zone_id]:
            self.coordinator.require_hot_water_mode(self.zone_id)
            if not self.is_on:
                return
            await self.api.async_set_hot_water_mode(self.zone_id, "schedule")
            await self.coordinator.async_refresh()


class RemehaHomePreheatSwitch(RemehaHomeSwitch):
    """Enable or disable preheat while keeping sibling zone states intact."""

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        api: RemehaHomeAPI,
        coordinator: RemehaHomeUpdateCoordinator,
        appliance_id: str,
        climate_zone_id: str,
    ) -> None:
        """Create a preheat switch entity for one climate zone."""
        super().__init__(
            api,
            coordinator,
            climate_zone_id,
            SwitchEntityDescription(
                key="preheat",
                name="Preheat",
                device_class=SwitchDeviceClass.SWITCH,
            ),
        )
        self.appliance_id = appliance_id

    @property
    def _preheat(self) -> dict | None:
        data = self._data or {}
        preheat = data.get("preHeat")
        return preheat if isinstance(preheat, dict) else None

    @property
    def available(self) -> bool:
        """Require a confirmed boolean preheat state for this zone."""
        return (
            super().available
            and self.coordinator.get_preheat_value(self.zone_id) is not None
        )

    @property
    def is_on(self) -> bool | None:
        """Return whether preheat is enabled for this zone."""
        return self.coordinator.get_preheat_value(self.zone_id)

    @property
    def extra_state_attributes(self) -> dict[str, bool] | None:
        """Expose whether preheat is currently active when reported."""
        active = (self._preheat or {}).get("active")
        return {"active": active} if isinstance(active, bool) else None

    async def _async_set_enabled(self, enabled: bool) -> None:
        """Serialize appliance-wide preheat writes and retain confirmed values."""
        async with self.coordinator.preheat_locks[self.appliance_id]:
            appliance = next(
                (
                    item
                    for item in (self.coordinator.data or {}).get("appliances", [])
                    if item["applianceId"] == self.appliance_id
                ),
                None,
            )
            if (
                not super().available
                or appliance is None
                or not appliance.get("capabilityPreHeat")
            ):
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="preheat_unavailable"
                )
            payload: dict[str, bool] = {}
            for zone in appliance["climateZones"]:
                zone_id = zone["climateZoneId"]
                current = self.coordinator.get_preheat_value(zone_id)
                if current is None:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN, translation_key="preheat_unavailable"
                    )
                payload[zone_id] = current
            if self.zone_id not in payload:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="preheat_unavailable"
                )
            payload[self.zone_id] = enabled
            await self.api.async_set_pre_heat(self.appliance_id, payload)
            self.coordinator.record_preheat_write(self.zone_id, enabled)

    async def async_turn_on(self, **kwargs) -> None:
        """Turn preheat on for this climate zone."""
        await self._async_set_enabled(True)

    async def async_turn_off(self, **kwargs) -> None:
        """Turn preheat off for this climate zone."""
        await self._async_set_enabled(False)
