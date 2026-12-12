"""Coordinator for fetching the Remeha Home data."""

from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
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

from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.util import dt as dt_util

from .api import RemehaHomeAPI
from .const import DOMAIN
from .energy import EnergyReading, parse_energy
from .schedule import (
    Activities,
    SwitchPoint,
    heating_activities,
    hot_water_activities,
    parse_switch_points,
    week_schedule,
)

_LOGGER = logging.getLogger(__name__)

CONSUMPTION_INTERVAL_SECONDS = 15 * 60
SCHEDULE_INTERVAL_SECONDS = 15 * 60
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
    """Cache one clock program, without points until a read succeeds."""

    program: int
    last_attempt: float
    points: list[SwitchPoint] | None = None
    # Only heating reads these. Hot water setpoints come with every dashboard.
    activities: Activities | None = None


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
        self._energy: dict[str, _EnergyState] = {}
        self._schedules: dict[str, _ScheduleState] = {}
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

    async def _async_poll_and_prepare_data(self):
        """Prepare all required data before optional reads and publishing the snapshot."""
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

        # Energy commits a one-time reset, so any read that can still fail goes first.
        await self._async_update_schedules(appliances)
        await self._async_update_consumption(appliances)
        self.items = items
        self.device_info = device_info
        self.technical_info = technical_info
        return {**dashboard, "appliances": appliances}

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
                await self._async_update_schedule(
                    zone["climateZoneId"],
                    zone.get("activeHeatingClimateTimeProgramNumber"),
                    self.api.async_get_heating_time_program,
                    self.api.async_get_activities,
                )
            for zone in appliance["hotWaterZones"]:
                await self._async_update_schedule(
                    zone["hotWaterZoneId"],
                    zone.get("activeDwhTimeProgramNumber"),
                    self.api.async_get_hot_water_time_program,
                )

    async def _async_update_schedule(
        self,
        zone_id: str,
        program: int | None,
        read_program: Callable[[str, int], Awaitable[dict]],
        read_activities: Callable[[str], Awaitable[list[dict]]] | None = None,
    ) -> None:
        """Refresh a program periodically, or at once when another one becomes active."""
        if program is None:
            return
        attempt_time = monotonic()
        state = self._schedules.get(zone_id)
        if state is None or state.program != program:
            state = _ScheduleState(program, attempt_time)
        elif attempt_time - state.last_attempt < SCHEDULE_INTERVAL_SECONDS:
            return

        state = replace(state, last_attempt=attempt_time)
        with _optional_read("schedule"):
            points = parse_switch_points(await read_program(zone_id, program))
            activities = None
            if read_activities:
                activities = heating_activities(await read_activities(zone_id))
            state = replace(state, points=points, activities=activities)
        self._schedules[zone_id] = state

    def get_schedule(self, zone_id: str, program: int | None) -> dict[str, list[dict]] | None:
        """Return the week of a zone's program, or None if that program was not read."""
        state = self._schedules.get(zone_id)
        if state is None or state.program != program or state.points is None:
            return None
        activities = state.activities
        if activities is None:
            activities = hot_water_activities(self.items[zone_id])
        return week_schedule(state.points, activities)

    def get_by_id(self, item_id: str):
        """Return item with the specified item id."""
        return self.items.get(item_id)

    def get_device_info(self, item_id: str):
        """Return device info for the item with the specified id."""
        return self.device_info.get(item_id)
