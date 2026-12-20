"""Platform for sensor integration."""

from __future__ import annotations
import logging


from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
import homeassistant.util.dt as dt_util

from .const import (
    APPLIANCE_SENSOR_TYPES,
    CLIMATE_ZONE_CLOCK_PROGRAM,
    CLIMATE_ZONE_SENSOR_TYPES,
    DOMAIN,
    HOT_WATER_ZONE_CLOCK_PROGRAM,
    HOT_WATER_ZONE_SENSOR_TYPES,
    NATURAL_GAS_VOLUME_SENSOR_TYPES,
    PRODUCER_SENSOR_TYPES,
)
from .coordinator import RemehaHomeUpdateCoordinator

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up the Remeha Home sensor entities from a config entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    entities = []
    for appliance in coordinator.data["appliances"]:
        appliance_id = appliance["applianceId"]
        for entity_description in APPLIANCE_SENSOR_TYPES:
            entities.append(
                RemehaHomeSensor(coordinator, appliance_id, entity_description)
            )

        for climate_zone in appliance["climateZones"]:
            climate_zone_id = climate_zone["climateZoneId"]
            for entity_description in CLIMATE_ZONE_SENSOR_TYPES:
                entities.append(
                    RemehaHomeSensor(coordinator, climate_zone_id, entity_description)
                )
            entities.append(
                RemehaHomeClockProgramSensor(
                    coordinator, climate_zone_id, CLIMATE_ZONE_CLOCK_PROGRAM
                )
            )

        for hot_water_zone in appliance["hotWaterZones"]:
            hot_water_zone_id = hot_water_zone["hotWaterZoneId"]
            for entity_description in HOT_WATER_ZONE_SENSOR_TYPES:
                entities.append(
                    RemehaHomeSensor(coordinator, hot_water_zone_id, entity_description)
                )
            if hot_water_zone.get(HOT_WATER_ZONE_CLOCK_PROGRAM.key) is not None:
                entities.append(
                    RemehaHomeClockProgramSensor(
                        coordinator, hot_water_zone_id, HOT_WATER_ZONE_CLOCK_PROGRAM
                    )
                )

    async_add_entities(entities)

    added_source_keys: set[tuple[str, str]] = set()

    @callback
    def _add_producer_entities() -> None:
        new_entities = []
        for source_id, meta in coordinator.producers.items():
            descriptions = list(PRODUCER_SENSOR_TYPES.get(meta["energy_type"], ()))
            if meta["energy_type"] == "NaturalGas" and meta["has_gas_volume"]:
                descriptions.extend(NATURAL_GAS_VOLUME_SENSOR_TYPES)
            for description in descriptions:
                key = (source_id, description.key)
                if key in added_source_keys:
                    continue
                added_source_keys.add(key)
                new_entities.append(RemehaHomeSensor(coordinator, source_id, description))
        if new_entities:
            async_add_entities(new_entities)

    _add_producer_entities()
    entry.async_on_unload(coordinator.async_add_listener(_add_producer_entities))


class RemehaHomeSensor(CoordinatorEntity, SensorEntity):
    """Representation of a Sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: RemehaHomeUpdateCoordinator,
        item_id: str,
        entity_description: SensorEntityDescription,
    ) -> None:
        """Create a Remeha Home sensor entity."""
        super().__init__(coordinator)
        self.entity_description = entity_description
        self.item_id = item_id
        self._attr_unique_id = "_".join([DOMAIN, self.item_id, entity_description.key])

    @property
    def _data(self):
        """Return the appliance data for this sensor."""
        return self.coordinator.get_by_id(self.item_id)

    @property
    def native_value(self):
        """Return the measurement value for this sensor."""
        data = self._data
        for part in self.entity_description.key.split("."):
            # If the key is missing for some reason, don't crash, instead return None
            if part not in data:
                _LOGGER.warning(
                    "Key not found in data: %s", self.entity_description.key
                )
                return None
            data = data[part]
        value = data

        if self.entity_description.device_class == SensorDeviceClass.TIMESTAMP:
            # Schedule times are local despite their Z suffix. Year 1 means unset.
            timestamp = dt_util.parse_datetime(value or "")
            if timestamp is None or timestamp.year == 1:
                return None
            return timestamp.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)

        return value

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this device."""
        return self.coordinator.get_device_info(self.item_id)


class RemehaHomeClockProgramSensor(RemehaHomeSensor):
    """The number of the active clock program, with its weekly schedule."""

    # The week is large and rarely changes.
    _unrecorded_attributes = frozenset({"schedule"})

    @property
    def extra_state_attributes(self) -> dict:
        """Return the schedule of the program shown in the state."""
        return {"schedule": self.coordinator.get_schedule(self.item_id, self.native_value)}
