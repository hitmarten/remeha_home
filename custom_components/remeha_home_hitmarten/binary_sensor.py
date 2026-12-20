"""Platform for binary sensor integration."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date
import logging

from aiohttp import ClientResponseError
import voluptuous as vol

from homeassistant.components.binary_sensor import (
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .api import RemehaHomeAPI
from .const import (
    APPLIANCE_BINARY_SENSOR_TYPES,
    CLIMATE_ZONE_BINARY_SENSOR_TYPES,
    DOMAIN,
    HOT_WATER_ZONE_BINARY_SENSOR_TYPES,
)
from .coordinator import RemehaHomeUpdateCoordinator
from .holiday import is_holiday_active, parse_holiday_date

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the Remeha Home binary sensor entities from a config entry."""
    api: RemehaHomeAPI = hass.data[DOMAIN][entry.entry_id]["api"]
    coordinator: RemehaHomeUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    entities = []
    for appliance in coordinator.data["appliances"]:
        appliance_id = appliance["applianceId"]
        for entity_description, transform_func in APPLIANCE_BINARY_SENSOR_TYPES:
            if appliance.get(entity_description.key) is not None:
                entities.append(
                    RemehaHomeBinarySensor(
                        coordinator, appliance_id, entity_description, transform_func
                    )
                )

        for climate_zone in appliance["climateZones"]:
            climate_zone_id = climate_zone["climateZoneId"]
            for (
                entity_description,
                transform_func,
            ) in CLIMATE_ZONE_BINARY_SENSOR_TYPES:
                entities.append(
                    RemehaHomeBinarySensor(
                        coordinator,
                        climate_zone_id,
                        entity_description,
                        transform_func,
                    )
                )

        for hot_water_zone in appliance["hotWaterZones"]:
            hot_water_zone_id = hot_water_zone["hotWaterZoneId"]
            for (
                entity_description,
                transform_func,
            ) in HOT_WATER_ZONE_BINARY_SENSOR_TYPES:
                entities.append(
                    RemehaHomeBinarySensor(
                        coordinator,
                        hot_water_zone_id,
                        entity_description,
                        transform_func,
                    )
                )

    async_add_entities(entities)

    added_holiday: set[str] = set()

    @callback
    def _add_holiday_sensors() -> None:
        new_entities = []
        for appliance in (coordinator.data or {}).get("appliances", []):
            appliance_id = appliance["applianceId"]
            if appliance_id not in added_holiday and is_holiday_active(appliance) is not None:
                added_holiday.add(appliance_id)
                new_entities.append(
                    RemehaHomeHolidayModeBinarySensor(api, coordinator, entry, appliance_id)
                )
        if new_entities:
            async_add_entities(new_entities)

    _add_holiday_sensors()
    entry.async_on_unload(coordinator.async_add_listener(_add_holiday_sensors))

    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        "set_holiday_mode",
        {
            vol.Required("start_date"): cv.date,
            vol.Required("end_date"): cv.date,
        },
        "async_set_holiday_mode",
    )
    platform.async_register_entity_service(
        "cancel_holiday_mode",
        {},
        "async_cancel_holiday_mode",
    )


class RemehaHomeBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Representation of a binary sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: RemehaHomeUpdateCoordinator,
        item_id: str,
        entity_description: BinarySensorEntityDescription,
        transform_func: Callable[[str | bool | None], bool | None],
    ) -> None:
        """Create a Remeha Home binary sensor entity."""
        super().__init__(coordinator)
        self.entity_description = entity_description
        self.transform_func = transform_func
        self.item_id = item_id
        self._attr_unique_id = "_".join([DOMAIN, self.item_id, entity_description.key])

    @property
    def _data(self):
        """Return the appliance data for this sensor."""
        return self.coordinator.get_by_id(self.item_id)

    @property
    def is_on(self) -> bool | None:
        """Return the measurement value for this sensor."""
        return self.transform_func(self._data.get(self.entity_description.key))

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this device."""
        return self.coordinator.get_device_info(self.item_id)


class RemehaHomeHolidayModeBinarySensor(CoordinatorEntity, BinarySensorEntity):
    """Expose appliance holiday status and scheduling/cancellation actions."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:bag-suitcase"

    def __init__(
        self,
        api: RemehaHomeAPI,
        coordinator: RemehaHomeUpdateCoordinator,
        entry: ConfigEntry,
        appliance_id: str,
    ) -> None:
        """Create a holiday mode binary sensor for an appliance."""
        super().__init__(coordinator)
        self.api = api
        self.entry = entry
        self.appliance_id = appliance_id
        self._attr_unique_id = f"{DOMAIN}_{appliance_id}_holiday_mode"
        self._attr_name = "Holiday Mode"

    @property
    def _appliance(self) -> dict:
        return self.coordinator.get_by_id(self.appliance_id) or {}

    @property
    def available(self) -> bool:
        """Require a boolean holiday active state from the appliance."""
        return super().available and is_holiday_active(self._appliance) is not None

    @property
    def is_on(self) -> bool | None:
        """Return whether holiday mode is currently active."""
        return is_holiday_active(self._appliance)

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        """Expose scheduled start and return dates, or None when unset."""
        schedule = self._appliance.get("holidaySchedule")
        if not isinstance(schedule, dict):
            return {"start_date": None, "end_date": None}
        return {
            "start_date": parse_holiday_date(schedule.get("startTime")),
            "end_date": parse_holiday_date(schedule.get("endTime")),
        }

    @property
    def device_info(self) -> DeviceInfo:
        """Link to the parent appliance device."""
        return self.coordinator.get_device_info(self.appliance_id)

    async def async_set_holiday_mode(self, start_date: date, end_date: date) -> None:
        """Schedule a whole-day holiday period (end_date is the return day)."""
        if end_date <= start_date:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="holiday_invalid_range"
            )
        if end_date <= dt_util.now().date():
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="holiday_end_in_past"
            )
        try:
            await self.api.async_set_holiday_schedule(
                self.appliance_id, start_date, end_date
            )
        except ConfigEntryAuthFailed:
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="holiday_request_failed"
            ) from None
        except ClientResponseError as err:
            if err.status == 401:
                self.entry.async_start_reauth(self.hass)
            _LOGGER.warning("Holiday schedule request returned HTTP %s", err.status)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="holiday_request_failed"
            ) from None
        except Exception:
            _LOGGER.warning("Holiday schedule request failed")
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="holiday_request_failed"
            ) from None
        self.coordinator.record_holiday_dates_write(self.appliance_id, start_date, end_date)
        await self.coordinator.async_request_refresh()

    async def async_cancel_holiday_mode(self) -> None:
        """Cancel an active or scheduled holiday period."""
        try:
            await self.api.async_cancel_holiday_schedule(self.appliance_id)
        except ConfigEntryAuthFailed:
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="holiday_request_failed"
            ) from None
        except ClientResponseError as err:
            if err.status == 401:
                self.entry.async_start_reauth(self.hass)
            _LOGGER.warning("Holiday cancel request returned HTTP %s", err.status)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="holiday_request_failed"
            ) from None
        except Exception:
            _LOGGER.warning("Holiday cancel request failed")
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="holiday_request_failed"
            ) from None
        self.coordinator.record_holiday_dates_write(self.appliance_id, None, None)
        await self.coordinator.async_request_refresh()
