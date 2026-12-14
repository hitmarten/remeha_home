"""Coordinator for fetching the Remeha Home data."""

import asyncio
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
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

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.util import dt as dt_util

from .api import RemehaHomeAPI
from .const import DOMAIN
from .energy import EnergyReading, parse_energy
from .schedule import heating_activities, hot_water_activities, week_schedule

_LOGGER = logging.getLogger(__name__)

CONSUMPTION_INTERVAL_SECONDS = 15 * 60
SCHEDULE_INTERVAL_SECONDS = 15 * 60
SCHEDULE_TIMEOUT_SECONDS = 10
ROLLOVER_HOUR = 6
FAILURE_LIMIT = 3


@contextmanager
def _optional_read(name: str):
    """Isolate failures of an optional read, allowing authentication errors through."""
    try:
        yield
    except ConfigEntryAuthFailed:
        raise
    except (ContentTypeError, JSONDecodeError, UnicodeDecodeError):
        _LOGGER.warning("Could not decode %s response as JSON", name)
    except ClientResponseError as err:
        if err.status == 401:
            raise
        _LOGGER.warning("%s request returned HTTP %s", name.capitalize(), err.status)
    except TimeoutError:
        _LOGGER.warning("%s request timed out", name.capitalize())
    except (ClientError, ConnectionError):
        _LOGGER.warning("%s request failed", name.capitalize())
    except Exception:
        # Never log raw response contents or let malformed optional data disable climate.
        _LOGGER.warning("Unexpected %s response", name)


@dataclass(frozen=True)
class _ScheduleState:
    """Cache one clock program, without a week until a read succeeds."""

    program: int
    last_attempt: float
    week: dict[str, list[dict]] | None


@dataclass(frozen=True)
class _EnergyState:
    """Track the visible day and buffer new readings while yesterday finishes."""

    day: date
    reading: EnergyReading
    last_attempt: float
    pending: EnergyReading = field(default_factory=EnergyReading)
    observed_counters: dict[str, float] = field(default_factory=dict)
    unchanged_since: float = 0.0

    def observe(
        self, sample: EnergyReading, attempt_time: float, pending: EnergyReading | None = None
    ) -> "_EnergyState":
        """Time complete cloud observations independently of the published totals."""
        reading = self.reading.merge(sample)
        complete = (
            sample.counters.keys() == reading.counters.keys()
            and sample.contributors == reading.contributors
        )
        # A partial report cannot confirm stability. A downward correction can
        # settle even though the published counter must never go backwards.
        observed = sample.counters if complete else {}
        unchanged = (
            observed == self.observed_counters
            and sample.contributors == self.reading.contributors
        )
        return _EnergyState(
            day=self.day,
            reading=reading,
            last_attempt=attempt_time,
            pending=pending if pending is not None else self.pending,
            observed_counters=observed,
            unchanged_since=self.unchanged_since if unchanged else monotonic(),
        )

    def rollover(self, today: date) -> tuple["_EnergyState", dict]:
        """Expose a reset for one refresh only if yesterday had known counters."""
        state = _EnergyState(today, self.pending, self.last_attempt)
        if self.reading.counters:
            return state, self.reading.sensor_values(reset=True)
        return state, self.pending.sensor_values()


@dataclass
class _ZoneActivities:
    """Share one activity read between cooling detection and heating schedules."""

    capability: bool = False
    can_cool: bool = False
    entries: list[dict] | None = None
    last_attempt: float | None = None

    def due(self, now: float) -> bool:
        """Keep program changes from extending the lifetime of cached activities."""
        return self.last_attempt is None or now - self.last_attempt >= SCHEDULE_INTERVAL_SECONDS


class RemehaHomeUpdateCoordinator(DataUpdateCoordinator):
    """Remeha Home update coordinator."""

    def __init__(
        self, hass: HomeAssistant, api: RemehaHomeAPI, entry: ConfigEntry | None = None
    ) -> None:
        """Initialize Remeha Home update coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(seconds=60),
        )
        self.api = api
        self.items = {}
        self.device_info = {}
        self._appliance_device_ids: dict[str, str] = {}
        self.technical_info = {}
        self.hot_water_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._energy: dict[str, _EnergyState] = {}
        self._schedules: dict[str, _ScheduleState] = {}
        self._activities: dict[str, _ZoneActivities] = defaultdict(_ZoneActivities)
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

    async def _async_read_consumption(self, appliance_id: str, day: date) -> EnergyReading:
        """Read one day, returning no counters if the optional request fails."""
        with _optional_read("consumption"):
            response = await self.api.async_get_daily_consumption(appliance_id, day)
            records = response["data"]
            if not isinstance(records, list):
                raise TypeError("Expected consumption records")
            _LOGGER.debug("Consumption record count is %s", len(records))
            return parse_energy(records, day)
        return EnergyReading()

    async def _async_read_activities(self, zone_id: str) -> list[dict]:
        """Reuse recent activity data when a different program is selected."""
        state = self._activities[zone_id]
        now = monotonic()
        if state.due(now):
            state.last_attempt = now
            state.entries = None
            try:
                entries = await self.api.async_get_activities(zone_id)
            except (ConfigEntryAuthFailed, ClientResponseError) as err:
                if isinstance(err, ConfigEntryAuthFailed) or err.status == 401:
                    state.last_attempt = None
                raise
            if not isinstance(entries, list) or not entries:
                raise ValueError("Missing zone activities")
            types = {activity["type"] for activity in entries}
            # A missing or unrecognised type cannot rule out cooling.
            if not types <= {"Heating", "Cooling"}:
                raise ValueError("Incomplete activity types")
            state.can_cool = state.capability or "Cooling" in types
            state.entries = entries
        if state.entries is None:
            raise ValueError("No current zone activities")
        return state.entries

    async def _async_poll_and_prepare_data(self):
        """Prepare all required data before optional reads and publishing the snapshot."""
        dashboard = await self.api.async_get_dashboard()
        appliances = [{**appliance} for appliance in dashboard["appliances"]]
        _LOGGER.debug("Dashboard appliance count is %s", len(appliances))

        # Loaded entities still query their IDs when a dashboard omits a zone.
        items = self.items.copy()
        pending_devices = []
        technical_info = self.technical_info.copy()
        for appliance in appliances:
            appliance_id = appliance["applianceId"]
            items[appliance_id] = appliance
            # Without a pressure sensor, Remeha reports that the pressure is not OK.
            if appliance.get("waterPressure") is None:
                appliance["waterPressureOK"] = None

            if appliance_id not in technical_info:
                technical_info[appliance_id] = (
                    await self.api.async_get_appliance_technical_information(appliance_id)
                )
                _LOGGER.debug("Technical information request succeeded")

            appliance_fields = {
                "identifiers": {(DOMAIN, appliance_id)},
                "name": appliance["houseName"],
                "manufacturer": "Remeha",
                "model": technical_info[appliance_id]["applianceName"],
            }
            zones = {}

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
                zones[climate_zone_id] = {
                    "identifiers": {(DOMAIN, climate_zone_id)},
                    "name": climate_zone["name"],
                    "manufacturer": "Remeha",
                    "model": gateway_info["name"],
                    "hw_version": gateway_info["hardwareVersion"],
                    "sw_version": gateway_info["softwareVersion"],
                }

            for hot_water_zone in appliance["hotWaterZones"]:
                hot_water_zone_id = hot_water_zone["hotWaterZoneId"]
                items[hot_water_zone_id] = hot_water_zone
                zones[hot_water_zone_id] = {
                    "identifiers": {(DOMAIN, hot_water_zone_id)},
                    "name": hot_water_zone["name"],
                    "manufacturer": "Remeha",
                    "model": "Hot Water Zone",
                }
            pending_devices.append((appliance_id, appliance_fields, zones))

        # Energy commits a one-time reset, so any read that can still fail goes first.
        await self._async_update_schedules(appliances)
        await self._async_update_consumption(appliances)

        # Wait for the complete snapshot before making any registry changes.
        device_info = self.device_info.copy()
        for appliance_id, appliance_fields, zones in pending_devices:
            zone_link_fields = self._register_appliance(appliance_id, appliance_fields)
            device_info[appliance_id] = DeviceInfo(**appliance_fields)
            for zone_id, zone_fields in zones.items():
                device_info[zone_id] = DeviceInfo(**zone_fields, **zone_link_fields)

        self.items = items
        self.device_info = device_info
        self.technical_info = technical_info
        return {**dashboard, "appliances": appliances}

    def _register_appliance(self, appliance_id: str, appliance_fields: dict) -> dict:
        """Register once per entry load and select the supported zone link field."""
        if self.config_entry is None:
            return {}
        if appliance_id not in self._appliance_device_ids:
            device = device_registry.async_get(self.hass).async_get_or_create(
                config_entry_id=self.config_entry.entry_id, **appliance_fields
            )
            self._appliance_device_ids[appliance_id] = device.id
        if "via_device_id" in DeviceInfo.__annotations__:
            return {"via_device_id": self._appliance_device_ids[appliance_id]}
        return {"via_device": (DOMAIN, appliance_id)}

    async def _async_update_consumption(self, appliances: list[dict]) -> None:
        """Commit all appliances together in case a later request needs reauthentication."""
        states = self._energy.copy()
        local_now = dt_util.now()
        for appliance in appliances:
            appliance_id = appliance["applianceId"]
            state, values = await self._async_poll_energy(
                appliance_id, states.get(appliance_id), local_now
            )
            appliance["consumptionData"] = values
            states[appliance_id] = state
        self._energy = states

    async def _async_poll_energy(
        self, appliance_id: str, previous: _EnergyState | None, local_now: datetime
    ) -> tuple[_EnergyState, dict]:
        """Publish one reset between the last confirmed day and the next."""
        today = local_now.date()
        attempt_time = monotonic()
        yesterday = today - timedelta(days=1)
        if previous and attempt_time - previous.last_attempt < CONSUMPTION_INTERVAL_SECONDS:
            # The cutoff can fall between energy polls. Release any buffered
            # readings without an extra cloud request.
            if previous.day == yesterday and local_now.hour >= ROLLOVER_HOUR:
                return previous.rollover(today)
            return previous, previous.reading.sensor_values()

        fresh = await self._async_read_consumption(appliance_id, today)
        # On startup we cannot know whether yesterday has already been counted.
        if previous is None:
            previous = _EnergyState(today, EnergyReading(), attempt_time)
        if previous.day == today:
            state = previous.observe(fresh, attempt_time)
            return state, state.reading.sensor_values()

        current = previous.pending.merge(fresh) if previous.day == yesterday else fresh
        if previous.day == yesterday and local_now.hour < ROLLOVER_HOUR:
            yesterday_sample = await self._async_read_consumption(appliance_id, yesterday)
            state = previous.observe(yesterday_sample, attempt_time, current)
            stable = (
                state.observed_counters
                and monotonic() - state.unchanged_since >= CONSUMPTION_INTERVAL_SECONDS
            )
            if not (current.counters and stable):
                return state, state.reading.sensor_values()
        else:
            state = _EnergyState(previous.day, previous.reading, attempt_time, current)

        return state.rollover(today)

    async def _async_update_schedules(self, appliances: list[dict]) -> None:
        """Read the active clock program of every zone that reports one."""
        for appliance in appliances:
            for zone in appliance["climateZones"]:
                zone_id = zone["climateZoneId"]
                state = self._activities[zone_id]
                capability = zone.get("capabilityCooling")
                if isinstance(capability, bool):
                    state.capability = capability
                if state.capability:
                    state.can_cool = True

                program = zone.get("activeHeatingClimateTimeProgramNumber")
                if program is not None:
                    await self._async_update_schedule(
                        zone, zone_id, program, self._async_read_heating_schedule, state
                    )
                elif not state.capability and state.due(monotonic()):
                    # No heating program will fetch activities for this zone.
                    with _optional_read("activities"):
                        async with asyncio.timeout(SCHEDULE_TIMEOUT_SECONDS):
                            await self._async_read_activities(zone_id)
                zone["canCool"] = state.can_cool
            for zone in appliance["hotWaterZones"]:
                await self._async_update_schedule(
                    zone,
                    zone["hotWaterZoneId"],
                    zone.get("activeDwhTimeProgramNumber"),
                    self._async_read_hot_water_schedule,
                )

    async def _async_read_heating_schedule(self, zone: dict, program: int) -> dict:
        zone_id = zone["climateZoneId"]
        # Learn cooling support even when the program endpoint is unavailable.
        activities = await self._async_read_activities(zone_id)
        response = await self.api.async_get_heating_time_program(zone_id, program)
        return week_schedule(response, heating_activities(activities), program)

    async def _async_read_hot_water_schedule(self, zone: dict, program: int) -> dict:
        response = await self.api.async_get_hot_water_time_program(zone["hotWaterZoneId"], program)
        return week_schedule(response, hot_water_activities(zone), program)

    async def _async_update_schedule(
        self,
        zone: dict,
        zone_id: str,
        program: int | None,
        read: Callable[[dict, int], Awaitable[dict]],
        activities: _ZoneActivities | None = None,
    ) -> None:
        """Refresh a program periodically, or at once when another one becomes active."""
        if program is None:
            return
        attempt_time = monotonic()
        week = None
        state = self._schedules.get(zone_id)
        if state is not None and state.program == program:
            if attempt_time - state.last_attempt < SCHEDULE_INTERVAL_SECONDS and (
                activities is None or not activities.due(attempt_time)
            ):
                return
            week = state.week

        with _optional_read("schedule"):
            # The thermostat waits for this read, so give up well before the API does.
            async with asyncio.timeout(SCHEDULE_TIMEOUT_SECONDS):
                week = await read(zone, program)
        self._schedules[zone_id] = _ScheduleState(program, attempt_time, week)

    def get_schedule(self, zone_id: str, program: int | None) -> dict[str, list[dict]] | None:
        """Return the week of a zone's program, or None if that program was not read."""
        state = self._schedules.get(zone_id)
        # A program selected in Home Assistant is shown before its schedule is read.
        return state.week if state is not None and state.program == program else None

    def require_hot_water_mode(self, zone_id: str, expected: str | None = None) -> None:
        """Reject dependent writes when the last poll cannot confirm the zone mode."""
        # Transient failures reuse the dashboard, including any optimistic mode.
        if self.last_update_success and not self._consecutive_failures:
            for appliance in self.data["appliances"]:
                for zone in appliance["hotWaterZones"]:
                    if zone["hotWaterZoneId"] == zone_id and zone.get("dhwZoneMode"):
                        if expected is None or zone["dhwZoneMode"] == expected:
                            return
        raise HomeAssistantError(
            translation_domain=DOMAIN, translation_key="hot_water_mode_unconfirmed"
        )

    def get_by_id(self, item_id: str):
        """Return item with the specified item id."""
        return self.items.get(item_id)

    def get_device_info(self, item_id: str):
        """Return device info for the item with the specified id."""
        return self.device_info.get(item_id)
