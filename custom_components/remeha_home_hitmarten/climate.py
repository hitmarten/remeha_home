"""Platform for Remeha Home climate integration."""

from __future__ import annotations

import asyncio
from datetime import UTC, timedelta
import logging
from typing import Any

import voluptuous as vol

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, PRECISION_HALVES, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_platform
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .api import RemehaHomeAPI
from .const import DOMAIN
from .coordinator import RemehaHomeUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

REMEHA_MODE_TO_HVAC_MODE = {
    "Scheduling": HVACMode.AUTO,
    "TemporaryOverride": HVACMode.AUTO,
    "Manual": HVACMode.HEAT,
    "FrostProtection": HVACMode.OFF,
}

HVAC_MODE_TO_REMEHA_MODE = {
    HVACMode.AUTO: "Scheduling",
    HVACMode.HEAT: "Manual",
    HVACMode.HEAT_COOL: "Manual",
    HVACMode.OFF: "FrostProtection",
}

REMEHA_STATUS_TO_HVAC_ACTION = {
    "ProducingHeat": HVACAction.HEATING,
    "RequestingHeat": HVACAction.HEATING,
    "ProducingCold": HVACAction.COOLING,
    "RequestingCold": HVACAction.COOLING,
    "Idle": HVACAction.IDLE,
}

PRESET_INDEX_TO_PRESET_MODE = {
    1: "clock_program_1",
    2: "clock_program_2",
    3: "clock_program_3",
}

PRESET_MODE_TO_PRESET_INDEX = {
    "clock_program_1": 1,
    "clock_program_2": 2,
    "clock_program_3": 3,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Remeha Home climate entity from a config entry."""
    api = hass.data[DOMAIN][entry.entry_id]["api"]
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    entities = []
    for appliance in coordinator.data["appliances"]:
        for climate_zone in appliance["climateZones"]:
            climate_zone_id = climate_zone["climateZoneId"]
            entities.append(RemehaHomeClimateEntity(api, coordinator, climate_zone_id))

    async_add_entities(entities)

    entity_platform.async_get_current_platform().async_register_entity_service(
        "set_temporary_override",
        {
            vol.Required(ATTR_TEMPERATURE): vol.Coerce(float),
            vol.Required("duration"): vol.All(
                cv.time_period,
                vol.Range(min=timedelta(minutes=1), max=timedelta(days=7)),
            ),
        },
        "async_set_timed_override",
    )


class RemehaHomeClimateEntity(CoordinatorEntity, ClimateEntity):
    """Climate entity representing a Remeha Home climate zone."""

    _enable_turn_on_off_backwards_compatibility = False
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.PRESET_MODE
        | ClimateEntityFeature.TURN_OFF
        | ClimateEntityFeature.TURN_ON
    )
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_precision = PRECISION_HALVES
    _attr_has_entity_name = True
    _attr_name = None
    _attr_translation_key = "remeha_home_hitmarten"

    def __init__(
        self,
        api: RemehaHomeAPI,
        coordinator: RemehaHomeUpdateCoordinator,
        climate_zone_id: str,
    ) -> None:
        """Create a Remeha Home climate entity."""
        super().__init__(coordinator)
        self.api = api
        self.coordinator = coordinator
        self.climate_zone_id = climate_zone_id
        # A second write must not snapshot an unconfirmed mode or program.
        self._mode_lock = asyncio.Lock()

        self._attr_unique_id = "_".join([DOMAIN, self.climate_zone_id])

    @property
    def _data(self) -> dict:
        """Return the climate zone information from the coordinator."""
        return self.coordinator.get_by_id(self.climate_zone_id)

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this device."""
        return self.coordinator.get_device_info(self.climate_zone_id)

    @property
    def native_current_temperature(self) -> float | None:
        """Return the current temperature."""
        return self._data["roomTemperature"]

    @property
    def native_target_temperature(self) -> float | None:
        """Return the target temperature."""
        if self.hvac_mode == HVACMode.OFF:
            return None
        return self._data["setPoint"]

    # Home Assistant releases before 2026.11 read the original property names.
    if not hasattr(ClimateEntity, "native_temperature_unit"):
        _attr_temperature_unit = _attr_native_temperature_unit
        current_temperature = native_current_temperature
        target_temperature = native_target_temperature

    @property
    def min_temp(self) -> float:
        """Return the minimum temperature."""
        return self._data["setPointMin"]

    @property
    def max_temp(self) -> float:
        """Return the maximum temperature."""
        return self._data["setPointMax"]

    @property
    def hvac_mode(self) -> HVACMode | str | None:
        """Return hvac target hvac state."""
        mode = REMEHA_MODE_TO_HVAC_MODE.get(self._data["zoneMode"])
        # Remeha uses the same manual mode for heating and cooling.
        if mode == HVACMode.HEAT and self._data.get("canCool"):
            return HVACMode.HEAT_COOL
        return mode

    @property
    def hvac_modes(self) -> list[HVACMode] | list[str]:
        """Return the list of available operation modes."""
        modes = [HVACMode.OFF, HVACMode.HEAT, HVACMode.AUTO]
        if self._data.get("canCool"):
            # Home Assistant rejects unlisted modes. Keep Heat so existing
            # automations can still select the manual mode.
            modes.append(HVACMode.HEAT_COOL)
        return modes

    @property
    def hvac_action(self) -> HVACAction | str | None:
        """Return hvac action."""
        if self.hvac_mode == HVACMode.OFF:
            return HVACAction.OFF

        action = self._data["activeComfortDemand"]
        return REMEHA_STATUS_TO_HVAC_ACTION.get(action)

    @property
    def preset_mode(self) -> str | None:
        """Return the preset mode."""
        if self.hvac_mode == HVACMode.OFF:
            return "anti_frost"
        if self.hvac_mode in (HVACMode.HEAT, HVACMode.HEAT_COOL):
            return "manual"
        return PRESET_INDEX_TO_PRESET_MODE[
            self._data["activeHeatingClimateTimeProgramNumber"]
        ]

    @property
    def preset_modes(self) -> list[str]:
        """Return the list of available presets."""
        return list(PRESET_INDEX_TO_PRESET_MODE.values())

    @property
    def extra_state_attributes(self) -> dict[str, str | None]:
        """Return the UTC end of the active override, if the appliance reports one."""
        end_time = None
        # The cloud can keep an old end time briefly after the schedule resumes.
        if self._data["zoneMode"] == "TemporaryOverride":
            override = self._data.get("temporaryOverride") or {}
            end_time = dt_util.parse_datetime(override.get("endTime") or "")
        # The API uses year 1 for an unset time.
        if end_time is None or end_time.year == 1:
            return {"override_end_time": None}
        return {"override_end_time": end_time.astimezone(UTC).isoformat()}

    async def async_set_timed_override(
        self, temperature: float, duration: timedelta
    ) -> None:
        """Hold a temperature until an end time enforced by the appliance."""
        # Wait for pending mode changes so validation uses a confirmed mode.
        async with self._mode_lock:
            if self._data.get("capabilityTemporaryOverrideEndTime") is not True:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="timed_override_unsupported",
                )
            if self.hvac_mode != HVACMode.AUTO:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="timed_override_requires_auto",
                )
            if not self.min_temp <= temperature <= self.max_temp:
                raise ServiceValidationError(
                    translation_domain=DOMAIN,
                    translation_key="timed_override_temperature",
                    translation_placeholders={
                        "minimum": str(self.min_temp),
                        "maximum": str(self.max_temp),
                    },
                )
            async with self.coordinator.holiday_zone_command(self.climate_zone_id):
                await self.api.async_set_temporary_override(
                    self.climate_zone_id, temperature, dt_util.utcnow() + duration
                )
            await self.coordinator.async_request_refresh()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is None:
            return
        _LOGGER.debug("Setting temperature to %f", temperature)
        # Wait for pending mode changes: the mode decides what the temperature means.
        async with self._mode_lock:
            if self.hvac_mode == HVACMode.AUTO:
                write = self.api.async_set_temporary_override
            elif self.hvac_mode in (HVACMode.HEAT, HVACMode.HEAT_COOL):
                write = self.api.async_set_manual
            else:
                return
            async with self.coordinator.holiday_zone_command(self.climate_zone_id):
                await write(self.climate_zone_id, temperature)
            await self.coordinator.async_request_refresh()

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new operation mode."""
        async with self._mode_lock:
            await self._async_set_hvac_mode(hvac_mode)

    async def _async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Apply a mode while holding the zone's mode lock."""
        _LOGGER.debug("Setting operation mode to %s", hvac_mode)

        if hvac_mode not in self.hvac_modes:
            raise NotImplementedError()

        async with self.coordinator.holiday_zone_command(self.climate_zone_id):
            # A poll may replace this zone while the write is in flight.
            zone = self._data
            previous_mode = zone["zoneMode"]
            zone["zoneMode"] = HVAC_MODE_TO_REMEHA_MODE[hvac_mode]
            self.async_write_ha_state()

            try:
                if hvac_mode == HVACMode.AUTO:
                    await self.api.async_set_schedule(
                        self.climate_zone_id, zone["activeHeatingClimateTimeProgramNumber"]
                    )
                elif hvac_mode in (HVACMode.HEAT, HVACMode.HEAT_COOL):
                    await self.api.async_set_manual(self.climate_zone_id, zone["setPoint"])
                elif hvac_mode == HVACMode.OFF:
                    await self.api.async_set_off(self.climate_zone_id)
            except Exception:
                zone["zoneMode"] = previous_mode
                self.async_write_ha_state()
                raise

        await self.coordinator.async_request_refresh()

    async def async_turn_on(self) -> None:
        """Resume the active clock program only when leaving frost protection."""
        async with self._mode_lock:
            if self.hvac_mode == HVACMode.OFF:
                await self._async_set_hvac_mode(HVACMode.AUTO)

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Set new preset mode."""
        if preset_mode not in PRESET_MODE_TO_PRESET_INDEX:
            _LOGGER.error("Trying to set an unknown preset mode")
            return

        _LOGGER.debug("Setting preset mode to %s", preset_mode)
        async with self._mode_lock:
            async with self.coordinator.holiday_zone_command(self.climate_zone_id):
                await self._async_set_program(PRESET_MODE_TO_PRESET_INDEX[preset_mode])
            await self.coordinator.async_request_refresh()

    async def _async_set_program(self, target_program: int) -> None:
        """Activate a clock program while holding the zone's mode and holiday locks."""
        zone = self._data
        previous_mode = zone["zoneMode"]
        previous_program = zone["activeHeatingClimateTimeProgramNumber"]
        needs_schedule = self.hvac_mode != HVACMode.AUTO

        zone["zoneMode"] = HVAC_MODE_TO_REMEHA_MODE[HVACMode.AUTO]
        zone["activeHeatingClimateTimeProgramNumber"] = target_program
        self.async_write_ha_state()

        try:
            await self.api.async_activate_heating_time_program(
                self.climate_zone_id, target_program
            )
        except Exception:
            zone["zoneMode"] = previous_mode
            zone["activeHeatingClimateTimeProgramNumber"] = previous_program
            self.async_write_ha_state()
            raise

        if needs_schedule:
            try:
                await self.api.async_set_schedule(self.climate_zone_id, target_program)
            except Exception:
                # Activation succeeded. Undo only the rejected mode before a
                # refresh can reuse the cached zone during a cloud outage.
                zone["zoneMode"] = previous_mode
                self.async_write_ha_state()
                try:
                    await self.coordinator.async_refresh()
                except Exception:
                    _LOGGER.warning("Could not refresh after a partial program change")
                raise
