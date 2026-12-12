"""Coordinator for fetching the Remeha Home data."""

from datetime import date, timedelta
from json import JSONDecodeError
import logging
from time import monotonic

from aiohttp import (
    ClientConnectionError,
    ClientError,
    ClientPayloadError,
    ClientResponseError,
    ContentTypeError,
)

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.exceptions import ConfigEntryAuthFailed

from .api import RemehaHomeAPI
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

CONSUMPTION_INTERVAL_SECONDS = 15 * 60
FAILURE_LIMIT = 3

PRODUCER_STATS = [
    "energyConsumptionCH",
    "energyConsumptionDHW",
    "energyConsumptionCooling",
    "energyConsumptionTotal",
    "energyProductionCH",
    "energyProductionDHW",
    "energyProductionCooling",
    "energyProductionTotal",
]

APPLIANCE_CONSUMPTION_DEFAULT_DATA = {
    "heatingEnergyConsumed": 0.0,
    "hotWaterEnergyConsumed": 0.0,
    "coolingEnergyConsumed": 0.0,
    "heatingEnergyDelivered": 0.0,
    "hotWaterEnergyDelivered": 0.0,
    "coolingEnergyDelivered": 0.0,
    "energyConsumptionCHElectric": 0.0,
    "energyConsumptionDHWElectric": 0.0,
    "energyConsumptionCoolingElectric": 0.0,
    "energyConsumptionTotalElectric": 0.0,
    "energyProductionCHElectric": 0.0,
    "energyProductionDHWElectric": 0.0,
    "energyProductionCoolingElectric": 0.0,
    "energyProductionTotalElectric": 0.0,
    "energyConsumptionCHNaturalGas": 0.0,
    "energyConsumptionDHWNaturalGas": 0.0,
    "energyConsumptionCoolingNaturalGas": 0.0,
    "energyConsumptionTotalNaturalGas": 0.0,
    "energyProductionCHNaturalGas": 0.0,
    "energyProductionDHWNaturalGas": 0.0,
    "energyProductionCoolingNaturalGas": 0.0,
    "energyProductionTotalNaturalGas": 0.0,
    "seasonalEfficiencyElectric": 0.0,
}


def _process_consumption_data(response: dict) -> dict:
    """Return only reported metrics so omitted fields do not look like zeros."""
    records = response["data"]
    if not isinstance(records, list):
        raise TypeError("Expected consumption records")
    _LOGGER.debug("Consumption record count is %s", len(records))
    if not records:
        return {}

    record = records[0]
    totals = record.copy()
    if "producerPerformanceStatistics" not in record:
        # Some appliances only report aggregate energy readings.
        if not record.keys() & APPLIANCE_CONSUMPTION_DEFAULT_DATA.keys():
            raise ValueError("Missing consumption readings")
        return totals

    producers = record["producerPerformanceStatistics"]["producers"]
    if not isinstance(producers, list):
        raise TypeError("Expected producers")
    for producer in producers:
        energy_type = producer["energyType"]
        for stat in PRODUCER_STATS:
            value = producer.get(stat)
            if isinstance(value, int | float):
                key = f"{stat}{energy_type}"
                totals[key] = totals.get(key, 0.0) + value
        if "seasonalEfficiency" in producer:
            totals[f"seasonalEfficiency{energy_type}"] = producer["seasonalEfficiency"]
    return totals


class RemehaHomeUpdateCoordinator(DataUpdateCoordinator):
    """Remeha Home update coordinator."""

    def __init__(self, hass: HomeAssistant, api: RemehaHomeAPI) -> None:
        """Initialize Remeha Home update coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=60),
        )
        self.api = api
        self.items = {}
        self.device_info = {}
        self.technical_info = {}
        self._last_consumption_attempt = {}
        self._consumption_days = {}
        self._consecutive_failures = 0

    async def _async_update_data(self):
        """Fetch data, keeping cloud exception details out of coordinator logs."""
        try:
            data = await self._async_poll_and_prepare_data()
        except ContentTypeError:
            raise UpdateFailed("Cloud response did not contain JSON") from None
        except ClientResponseError as err:
            if err.status == 401:
                raise ConfigEntryAuthFailed("Cloud request returned HTTP 401") from None
            return self._transient_failure(f"Cloud request returned HTTP {err.status}")
        except TimeoutError:
            if self.data is None:
                raise TimeoutError("Cloud request timed out") from None
            return self._transient_failure("Cloud request timed out")
        except (ClientConnectionError, ClientPayloadError, ConnectionError):
            return self._transient_failure("Cloud connection failed")
        except ClientError:
            raise UpdateFailed("Cloud request failed") from None
        except (KeyError, TypeError, ValueError):
            raise UpdateFailed("Unexpected cloud response") from None

        self._consecutive_failures = 0
        return data

    def _transient_failure(self, reason: str) -> dict:
        """Keep a healthy snapshot available for two missed polls."""
        self._consecutive_failures += 1
        if (
            self.data is None
            or not self.last_update_success
            or self._consecutive_failures >= FAILURE_LIMIT
        ):
            raise UpdateFailed(reason) from None
        _LOGGER.debug("%s, using cached dashboard (failure %s)", reason, self._consecutive_failures)
        return self.data

    async def _async_read_consumption(self, appliance_id: str) -> dict | None:
        """Isolate optional energy failures, allowing authentication errors through."""
        try:
            response = await self.api.async_get_consumption_data_for_today(appliance_id)
            return _process_consumption_data(response)
        except ConfigEntryAuthFailed:
            raise
        except (ContentTypeError, JSONDecodeError, UnicodeDecodeError):
            _LOGGER.warning("Could not decode consumption response as JSON")
        except ClientResponseError as err:
            if err.status == 401:
                raise
            _LOGGER.warning("Consumption request returned HTTP %s", err.status)
        except TimeoutError:
            _LOGGER.warning("Consumption request timed out")
        except (ClientError, ConnectionError):
            _LOGGER.warning("Consumption request failed")
        except Exception:
            # Never log raw response contents or let malformed energy data disable climate.
            _LOGGER.warning("Unexpected consumption response")
        return None

    async def _async_poll_and_prepare_data(self):
        """Prepare all required data before polling energy and publishing the snapshot."""
        dashboard = await self.api.async_get_dashboard()
        appliances = [{**appliance} for appliance in dashboard["appliances"]]
        _LOGGER.debug("Dashboard appliance count is %s", len(appliances))

        # Loaded entities still query their IDs when a dashboard omits a zone.
        items = self.items.copy()
        device_info = self.device_info.copy()
        technical_info = self.technical_info.copy()
        for appliance in appliances:
            appliance_id = appliance["applianceId"]
            items[appliance_id] = appliance

            if appliance_id not in technical_info:
                technical_info[appliance_id] = (
                    await self.api.async_get_appliance_technical_information(appliance_id)
                )
                _LOGGER.debug("Technical information request succeeded")

            device_info[appliance_id] = DeviceInfo(
                identifiers={(DOMAIN, appliance_id)},
                name=appliance["houseName"],
                manufacturer="Remeha",
                model=technical_info[appliance_id]["applianceName"],
            )

            for climate_zone in appliance["climateZones"]:
                climate_zone_id = climate_zone["climateZoneId"]
                # This assumes that all climate zones for an appliance share the same gateway
                gateways = technical_info[appliance_id]["internetConnectedGateways"]

                if len(gateways) > 1:
                    _LOGGER.warning(
                        "Found %s gateways, using technical information from the first one",
                        len(gateways),
                    )

                if len(gateways) > 0:
                    gateway_info = gateways[0]
                else:
                    _LOGGER.warning("No gateways found, using unknown values")
                    gateway_info = {
                        "name": "Unknown",
                        "hardwareVersion": "Unknown",
                        "softwareVersion": "Unknown",
                    }

                items[climate_zone_id] = climate_zone
                device_info[climate_zone_id] = DeviceInfo(
                    identifiers={(DOMAIN, climate_zone_id)},
                    name=climate_zone["name"],
                    manufacturer="Remeha",
                    model=gateway_info["name"],
                    hw_version=gateway_info["hardwareVersion"],
                    sw_version=gateway_info["softwareVersion"],
                    via_device=(DOMAIN, appliance_id),
                )

            for hot_water_zone in appliance["hotWaterZones"]:
                hot_water_zone_id = hot_water_zone["hotWaterZoneId"]
                items[hot_water_zone_id] = hot_water_zone
                device_info[hot_water_zone_id] = DeviceInfo(
                    identifiers={(DOMAIN, hot_water_zone_id)},
                    name=hot_water_zone["name"],
                    manufacturer="Remeha",
                    model="Hot Water Zone",
                    via_device=(DOMAIN, appliance_id),
                )

        await self._async_update_consumption(appliances)
        self.items = items
        self.device_info = device_info
        self.technical_info = technical_info
        return {**dashboard, "appliances": appliances}

    async def _async_update_consumption(self, appliances: list[dict]) -> None:
        """Refresh due readings and preserve omitted fields within the same day."""
        attempts = self._last_consumption_attempt.copy()
        days = self._consumption_days.copy()
        for appliance in appliances:
            appliance_id = appliance["applianceId"]
            last_attempt = attempts.get(appliance_id)
            reading = self.items.get(appliance_id, {}).get(
                "consumptionData", APPLIANCE_CONSUMPTION_DEFAULT_DATA
            )
            now = monotonic()
            if last_attempt is None or now - last_attempt >= CONSUMPTION_INTERVAL_SECONDS:
                attempts[appliance_id] = now
                # Match the local calendar day used by the daily energy request.
                today = date.today()
                fresh = await self._async_read_consumption(appliance_id)
                if fresh is not None:
                    if days.get(appliance_id) != today:
                        reading = APPLIANCE_CONSUMPTION_DEFAULT_DATA
                    reading = {**reading, **fresh}
                    days[appliance_id] = today
            appliance["consumptionData"] = reading.copy()

        self._last_consumption_attempt = attempts
        self._consumption_days = days

    def get_by_id(self, item_id: str):
        """Return item with the specified item id."""
        return self.items.get(item_id)

    def get_device_info(self, item_id: str):
        """Return device info for the item with the specified id."""
        return self.device_info.get(item_id)
