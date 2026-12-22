"""Platform for Remeha Home hot water integration."""

from __future__ import annotations

from collections.abc import Awaitable
from typing import Any

from homeassistant.components.water_heater import (
    ATTR_OPERATION_MODE,
    STATE_ECO,
    WaterHeaterEntity,
    WaterHeaterEntityFeature,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import RemehaHomeAPI
from .const import DOMAIN
from .coordinator import RemehaHomeUpdateCoordinator

# Boost temporarily interrupts the schedule and returns to it.
REMEHA_MODE_TO_OPERATION = {
    "Scheduling": "schedule",
    "Boost": "schedule",
    "ContinuousComfort": "comfort",
    "Off": STATE_ECO,
}

# The reported mode and the endpoint that selects it.
OPERATION_TO_REMEHA_MODE = {
    "schedule": ("Scheduling", "schedule"),
    "comfort": ("ContinuousComfort", "continuous-comfort"),
    STATE_ECO: ("Off", "anti-frost"),
}

ACTIVITY_TO_SETPOINT_KEY = {
    "comfort": "comfortSetPoint",
    "reduced": "reducedSetpoint",
}

REQUIRED_KEYS = ("dhwZoneMode", "comfortSetPoint", "setPointRanges")


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up a water heater for each hot water zone that reports its controls."""
    api = hass.data[DOMAIN][entry.entry_id]["api"]
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    async_add_entities(
        RemehaHomeWaterHeaterEntity(api, coordinator, zone["hotWaterZoneId"])
        for appliance in coordinator.data["appliances"]
        for zone in appliance["hotWaterZones"]
        if all(zone.get(key) is not None for key in REQUIRED_KEYS)
    )


class RemehaHomeWaterHeaterEntity(CoordinatorEntity, WaterHeaterEntity):
    """Water heater entity representing a Remeha Home hot water zone."""

    _attr_supported_features = (
        WaterHeaterEntityFeature.TARGET_TEMPERATURE
        | WaterHeaterEntityFeature.OPERATION_MODE
    )
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_operation_list = list(OPERATION_TO_REMEHA_MODE)
    _attr_has_entity_name = True
    _attr_name = None
    _attr_translation_key = "hot_water"

    def __init__(
        self,
        api: RemehaHomeAPI,
        coordinator: RemehaHomeUpdateCoordinator,
        hot_water_zone_id: str,
    ) -> None:
        """Create a Remeha Home water heater entity."""
        super().__init__(coordinator)
        self.api = api
        self.hot_water_zone_id = hot_water_zone_id
        self._write_lock = coordinator.hot_water_locks[hot_water_zone_id]
        self._attr_unique_id = "_".join([DOMAIN, hot_water_zone_id])

    @property
    def _data(self) -> dict:
        """Return the hot water zone information from the coordinator."""
        return self.coordinator.get_by_id(self.hot_water_zone_id)

    @property
    def _activity(self) -> str:
        """Return the activity whose setpoint currently applies."""
        zone = self._data
        eco = zone.get("reducedSetpoint")
        # The API rejects Eco setpoints for a combi, even if it reports one.
        if zone.get("dhwType") == "Combi" or eco is None:
            return "comfort"
        mode = zone["dhwZoneMode"]
        eco_scheduled = (
            mode == "Scheduling"
            and zone.get("targetSetpoint") == eco
            and eco != zone["comfortSetPoint"]
        )
        return "reduced" if mode == "Off" or eco_scheduled else "comfort"

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this device."""
        return self.coordinator.get_device_info(self.hot_water_zone_id)

    @property
    def current_operation(self) -> str | None:
        """Return the selected mode."""
        return REMEHA_MODE_TO_OPERATION.get(self._data["dhwZoneMode"])

    @property
    def native_current_temperature(self) -> float | None:
        """Return the water temperature, which a combi does not measure."""
        return self._data.get("dhwTemperature")

    @property
    def native_target_temperature(self) -> float | None:
        """Return the setpoint of the current activity."""
        return self._data[ACTIVITY_TO_SETPOINT_KEY[self._activity]]

    # Home Assistant releases before 2026.11 read the original property names.
    if not hasattr(WaterHeaterEntity, "native_temperature_unit"):
        _attr_temperature_unit = _attr_native_temperature_unit
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    @property
    def min_temp(self) -> float:
        """Return the lowest setpoint for the current activity."""
        return self._data["setPointRanges"][f"{self._activity}SetpointMin"]

    @property
    def max_temp(self) -> float:
        """Return the highest setpoint for the current activity."""
        return self._data["setPointRanges"][f"{self._activity}SetpointMax"]

    async def async_set_operation_mode(self, operation_mode: str) -> None:
        """Set new operation mode."""
        async with self._write_lock:
            await self._async_set_mode(operation_mode)

    async def _async_set_mode(self, operation_mode: str) -> str:
        """Change mode under the zone lock and return the expected dashboard mode."""
        if operation_mode not in OPERATION_TO_REMEHA_MODE:
            raise ServiceValidationError(
                translation_domain="water_heater",
                translation_key="not_valid_operation_mode",
                translation_placeholders={
                    "entity_id": self.entity_id,
                    "operation_mode": operation_mode,
                    "operation_list": ", ".join(self.operation_list),
                },
            )
        remeha_mode, endpoint = OPERATION_TO_REMEHA_MODE[operation_mode]
        async with self.coordinator.holiday_zone_command(self.hot_water_zone_id):
            await self._async_write(
                {"dhwZoneMode": remeha_mode},
                self.api.async_set_hot_water_mode(self.hot_water_zone_id, endpoint),
            )
        # Skip the refresh cooldown: the next command may depend on targetSetpoint.
        await self.coordinator.async_refresh()
        return remeha_mode

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Keep any requested mode and its setpoint in the same critical section."""
        temperature = kwargs[ATTR_TEMPERATURE]
        async with self._write_lock:
            expected = None
            if (operation_mode := kwargs.get(ATTR_OPERATION_MODE)) is not None:
                expected = await self._async_set_mode(operation_mode)
            self.coordinator.require_hot_water_mode(self.hot_water_zone_id, expected)
            # Home Assistant does not check water heater limits itself.
            if not self.min_temp <= temperature <= self.max_temp:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="hot_water_temperature_out_of_range",
                    translation_placeholders={
                        "min_temp": str(self.min_temp),
                        "max_temp": str(self.max_temp),
                    },
                )
            activity = self._activity
            await self._async_write(
                {
                    ACTIVITY_TO_SETPOINT_KEY[activity]: temperature,
                    "targetSetpoint": temperature,
                },
                self.api.async_set_hot_water_setpoint(
                    self.hot_water_zone_id, activity, temperature
                ),
            )
            await self.coordinator.async_refresh()

    async def _async_write(self, changes: dict, request: Awaitable[None]) -> None:
        """Show changes while sending them, restoring the zone if they are rejected."""
        # A poll may replace this zone while the write is in flight.
        zone = self._data
        previous = {key: zone.get(key) for key in changes}
        zone.update(changes)
        self.async_write_ha_state()

        try:
            await request
        except Exception:
            zone.update(previous)
            self.async_write_ha_state()
            raise
