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
from .energy import (
    EnergyReading,
    EnergySample,
    ProducerIdResolver,
    completed_day_limit,
    parse_energy_sample,
    producer_sensor_keys,
    valid_calorific_value,
)
from .schedule import heating_activities, hot_water_activities, week_schedule

_LOGGER = logging.getLogger(__name__)

CONSUMPTION_INTERVAL_SECONDS = 15 * 60
SCHEDULE_INTERVAL_SECONDS = 15 * 60
SCHEDULE_TIMEOUT_SECONDS = 10
PREHEAT_SETTLE_SECONDS = 2 * 60
ROLLOVER_HOUR = 6
FAILURE_LIMIT = 3
_UNSUPPORTED_CURVE_STATUSES = frozenset({404, 405, 501})


def _iso_date_or_none(raw: object) -> str | None:
    """Return an ISO date for non-empty non-year-1 timestamps."""
    if not isinstance(raw, str) or not raw:
        return None
    parsed = dt_util.parse_datetime(raw)
    if parsed is None or parsed.year == 1:
        return None
    return parsed.date().isoformat()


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


def _keep_factor(current: float | None, fresh: float | None) -> float | None:
    """Keep the first valid gas conversion factor seen for a day."""
    return current if current is not None else fresh


@dataclass(frozen=True)
class _EnergyState:
    """Track the visible day and buffer new readings while yesterday finishes."""

    day: date
    reading: EnergyReading
    last_attempt: float
    pending: EnergyReading = field(default_factory=EnergyReading)
    observed_counters: dict[str, float] = field(default_factory=dict)
    observed_sources: dict[str, dict[str, float]] = field(default_factory=dict)
    unchanged_since: float = 0.0
    gas_calorific_value: float | None = None
    pending_gas_calorific_value: float | None = None

    def observe(
        self,
        sample: EnergyReading,
        attempt_time: float,
        pending: EnergyReading | None = None,
        *,
        gas_calorific_value: float | None = None,
        pending_gas_calorific_value: float | None = None,
    ) -> "_EnergyState":
        """Time complete cloud observations independently of the published totals."""
        reading = self.reading.merge(sample)
        appliance_complete = (
            sample.counters.keys() == reading.counters.keys()
            and sample.contributors == reading.contributors
        )
        sources_complete = all(
            source_id in sample.sources
            and sample.sources[source_id].counters.keys() == known.counters.keys()
            for source_id, known in reading.sources.items()
            if known.counters
        )
        complete = appliance_complete and sources_complete
        # A partial report cannot confirm stability. A downward correction can
        # settle even though the published counter must never go backwards.
        observed = sample.counters if complete else {}
        observed_sources = (
            {sid: src.counters for sid, src in sample.sources.items()} if complete else {}
        )
        unchanged = (
            observed == self.observed_counters
            and sample.contributors == self.reading.contributors
            and observed_sources == self.observed_sources
        )
        return _EnergyState(
            day=self.day,
            reading=reading,
            last_attempt=attempt_time,
            pending=pending if pending is not None else self.pending,
            observed_counters=observed,
            observed_sources=observed_sources,
            unchanged_since=self.unchanged_since if unchanged else monotonic(),
            gas_calorific_value=(
                self.gas_calorific_value
                if gas_calorific_value is None
                else gas_calorific_value
            ),
            pending_gas_calorific_value=(
                self.pending_gas_calorific_value
                if pending_gas_calorific_value is None
                else pending_gas_calorific_value
            ),
        )

    def rollover(self, today: date) -> tuple["_EnergyState", EnergyReading, bool, float | None]:
        """Expose a reset for one refresh only if yesterday had known counters."""
        state = _EnergyState(
            today,
            self.pending,
            self.last_attempt,
            gas_calorific_value=self.pending_gas_calorific_value,
        )
        if self.reading.has_counters():
            return state, self.reading, True, self.gas_calorific_value
        return state, self.pending, False, self.pending_gas_calorific_value


@dataclass
class _ZoneActivities:
    """Share one activity read between cooling detection, schedules, and numbers."""

    capability: bool = False
    can_cool: bool = False
    entries: list[dict] | None = None
    last_attempt: float | None = None
    last_write: float | None = None
    write_seq: int = 0

    def due(self, now: float) -> bool:
        """Keep program changes from extending the lifetime of cached activities."""
        return self.last_attempt is None or now - self.last_attempt >= SCHEDULE_INTERVAL_SECONDS


@dataclass
class _HeatingCurveState:
    """Cache one climate zone's heating curve and unsupported status."""

    data: dict | None = None
    last_attempt: float | None = None
    last_write: float | None = None
    write_seq: int = 0
    unsupported: bool = False

    def due(self, now: float) -> bool:
        """Poll every 15 minutes unless marked unsupported."""
        if self.unsupported:
            return False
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
        self.producers: dict[str, dict] = {}
        self.producer_ids = ProducerIdResolver()
        self._persisted_producer_ids: dict[str, dict[str, str]] = {}
        self.on_producer_ids_changed: (
            Callable[[dict[str, dict[str, str]]], Awaitable[bool]] | None
        ) = None
        self.on_holiday_zone_command: Callable[[str], Awaitable[None]] | None = None
        self.hot_water_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.heating_curve_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.activity_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self.preheat_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._energy: dict[str, _EnergyState] = {}
        self._schedules: dict[str, _ScheduleState] = {}
        self._activities: dict[str, _ZoneActivities] = defaultdict(_ZoneActivities)
        self._heating_curves: dict[str, _HeatingCurveState] = defaultdict(_HeatingCurveState)
        self._preheat_written: dict[str, tuple[bool, float, int]] = {}
        self._preheat_write_seq = 0
        self._holiday_dates_written: dict[str, tuple[str | None, str | None, float, int]] = {}
        self._holiday_write_seq = 0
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

    async def _async_read_consumption(
        self,
        appliance: dict,
        day: date,
        resolver: ProducerIdResolver,
    ) -> EnergySample:
        """Read one day, returning no counters if the optional request fails."""
        appliance_id = appliance["applianceId"]
        with _optional_read("consumption"):
            response = await self.api.async_get_daily_consumption(appliance_id, day)
            records = response["data"]
            if not isinstance(records, list):
                raise TypeError("Expected consumption records")
            _LOGGER.debug("Consumption record count is %s", len(records))
            return parse_energy_sample(
                records,
                day,
                appliance_id=appliance_id,
                resolver=resolver,
                calorific_value=appliance.get("gasCalorificValue"),
                appliance_type=appliance.get("applianceType"),
            )
        return EnergySample()

    async def _async_read_activities(self, zone_id: str) -> list[dict]:
        """Reuse recent activity data when a different program is selected."""
        state = self._activities[zone_id]
        started_at = monotonic()
        if state.due(started_at):
            state.last_attempt = started_at
            start_seq = state.write_seq
            try:
                entries = await self.api.async_get_activities(zone_id)
            except (ConfigEntryAuthFailed, ClientResponseError) as err:
                if isinstance(err, ConfigEntryAuthFailed) or err.status == 401:
                    state.last_attempt = None
                raise
            # Discard a response that started before a confirmed write landed
            # (or during the settle window right after a 401 reset last_attempt).
            if state.write_seq != start_seq or (
                state.last_write is not None
                and started_at - state.last_write < SCHEDULE_INTERVAL_SECONDS
            ):
                if state.entries is None:
                    raise ValueError("No current zone activities")
                return state.entries
            if not isinstance(entries, list) or not entries:
                raise ValueError("Missing zone activities")
            if not all(isinstance(activity, dict) and "type" in activity for activity in entries):
                raise ValueError("Incomplete activity types")
            types = {activity["type"] for activity in entries}
            # A missing or unrecognised type cannot rule out cooling.
            if not types <= {"Heating", "Cooling"}:
                raise ValueError("Incomplete activity types")
            state.can_cool = state.capability or "Cooling" in types
            state.entries = entries
        if state.entries is None:
            raise ValueError("No current zone activities")
        return state.entries

    async def _async_update_heating_curve(self, zone_id: str) -> None:
        """Read a climate zone's heating curve every 15 minutes unless unsupported."""
        state = self._heating_curves[zone_id]
        started_at = monotonic()
        if not state.due(started_at):
            return
        state.last_attempt = started_at
        start_seq = state.write_seq
        data = None
        with _optional_read("heating curve"):
            try:
                async with asyncio.timeout(SCHEDULE_TIMEOUT_SECONDS):
                    data = await self.api.async_get_heating_curve(zone_id)
            except ConfigEntryAuthFailed:
                state.last_attempt = None
                raise
            except ClientResponseError as err:
                if err.status == 401:
                    state.last_attempt = None
                    raise
                if state.data is None and err.status in _UNSUPPORTED_CURVE_STATUSES:
                    state.unsupported = True
                    _LOGGER.debug("Heating curve is not supported for this climate zone")
                    return
                raise
        if data is None:
            return
        if state.write_seq != start_seq or (
            state.last_write is not None
            and started_at - state.last_write < SCHEDULE_INTERVAL_SECONDS
        ):
            return
        if isinstance(data, dict):
            state.data = dict(data)
        else:
            _LOGGER.warning("Unexpected heating curve response")

    def _apply_preheat_overlay(self, climate_zone: dict, poll_started_seq: int) -> None:
        """Keep a confirmed preheat write until a newer dashboard read matches or expires."""
        zone_id = climate_zone["climateZoneId"]
        written = self._preheat_written.get(zone_id)
        if written is None:
            return
        enabled, written_at, written_seq = written
        raw_preheat = climate_zone.get("preHeat")
        preheat = dict(raw_preheat) if isinstance(raw_preheat, dict) else {}
        reported = preheat.get("enabled")
        settling = monotonic() - written_at < PREHEAT_SETTLE_SECONDS
        if (reported is enabled and poll_started_seq >= written_seq) or not settling:
            del self._preheat_written[zone_id]
            return
        preheat["enabled"] = enabled
        climate_zone["preHeat"] = preheat

    def _apply_holiday_dates_overlay(self, appliance: dict, poll_started_seq: int) -> None:
        """Keep recently written holiday dates until the dashboard catches up or expires."""
        appliance_id = appliance["applianceId"]
        written = self._holiday_dates_written.get(appliance_id)
        if written is None:
            return
        start_iso, end_iso, written_at, written_seq = written
        raw = appliance.get("holidaySchedule")
        schedule = dict(raw) if isinstance(raw, dict) else {}
        reported_start = _iso_date_or_none(schedule.get("startTime"))
        reported_end = _iso_date_or_none(schedule.get("endTime"))
        settling = monotonic() - written_at < PREHEAT_SETTLE_SECONDS
        if (
            reported_start == start_iso
            and reported_end == end_iso
            and poll_started_seq >= written_seq
        ) or not settling:
            del self._holiday_dates_written[appliance_id]
            return
        schedule["startTime"] = f"{start_iso}T00:00:00Z" if start_iso else "0001-01-01T00:00:00Z"
        schedule["endTime"] = f"{end_iso}T00:00:00Z" if end_iso else "0001-01-01T00:00:00Z"
        appliance["holidaySchedule"] = schedule

    async def _async_poll_and_prepare_data(self):
        """Prepare all required data before optional reads and publishing the snapshot."""
        poll_started_seq = self._preheat_write_seq
        holiday_started_seq = self._holiday_write_seq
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
        staged_energy, staged_producers, staged_resolver, ids_changed = (
            await self._async_update_consumption(appliances)
        )
        snapshot = staged_resolver.snapshot()
        saved_ids = self._persisted_producer_ids
        if (
            self.on_producer_ids_changed is not None
            and (ids_changed or snapshot != saved_ids)
            and await self.on_producer_ids_changed(snapshot)
        ):
            saved_ids = snapshot

        # Wait for the complete snapshot and persistence before committing state.
        for appliance in appliances:
            self._apply_holiday_dates_overlay(appliance, holiday_started_seq)
            for climate_zone in appliance["climateZones"]:
                self._apply_preheat_overlay(climate_zone, poll_started_seq)
        device_info = self.device_info.copy()
        for appliance_id, appliance_fields, zones in pending_devices:
            zone_link_fields = self._register_appliance(appliance_id, appliance_fields)
            device_info[appliance_id] = DeviceInfo(**appliance_fields)
            for zone_id, zone_fields in zones.items():
                device_info[zone_id] = DeviceInfo(**zone_fields, **zone_link_fields)
            for source_id, meta in staged_producers.items():
                if meta["appliance_id"] != appliance_id:
                    continue
                items[source_id] = meta["values"]
                device_info[source_id] = DeviceInfo(
                    identifiers={(DOMAIN, source_id)},
                    name=meta["name"],
                    manufacturer="Remeha",
                    model=meta["model"],
                    **zone_link_fields,
                )

        self._energy = staged_energy
        self.producers = staged_producers
        self.producer_ids = staged_resolver
        self._persisted_producer_ids = saved_ids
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

    async def _async_update_consumption(
        self, appliances: list[dict]
    ) -> tuple[dict[str, _EnergyState], dict[str, dict], ProducerIdResolver, bool]:
        """Stage all appliances together in case a later request needs reauthentication."""
        states = self._energy.copy()
        producers = {source_id: meta.copy() for source_id, meta in self.producers.items()}
        previous_assignments = self.producer_ids.snapshot()
        resolver = ProducerIdResolver(previous_assignments)
        local_now = dt_util.now()
        for appliance in appliances:
            appliance_id = appliance["applianceId"]
            state, published, is_reset, factor, metadata = await self._async_poll_energy(
                appliance, states.get(appliance_id), local_now, resolver
            )
            appliance["consumptionData"] = published.sensor_values(reset=is_reset)
            states[appliance_id] = state
            for source_id, fresh_meta in metadata.items():
                existing = producers.get(source_id)
                has_gas_volume = (
                    (existing is not None and existing["has_gas_volume"])
                    or fresh_meta["has_gas_volume"]
                )
                # Keep an already disambiguated peer name if its sibling temporarily vanishes.
                if (
                    existing is not None
                    and existing.get("include_instance")
                    and not fresh_meta.get("include_instance")
                ):
                    name = existing["name"]
                    include_instance = True
                else:
                    name = fresh_meta["name"]
                    include_instance = fresh_meta.get("include_instance", False)
                producers[source_id] = {
                    **fresh_meta,
                    "name": name,
                    "include_instance": include_instance,
                    "has_gas_volume": has_gas_volume,
                }
            for source_id, meta in producers.items():
                if meta["appliance_id"] != appliance_id:
                    continue
                keys = producer_sensor_keys(
                    meta["energy_type"], include_gas_volume=meta["has_gas_volume"]
                )
                meta["values"] = published.source_sensor_values(
                    source_id,
                    keys,
                    reset=is_reset,
                    calorific_value=factor,
                )
        ids_changed = resolver.snapshot() != previous_assignments
        return states, producers, resolver, ids_changed

    async def _async_poll_energy(
        self,
        appliance: dict,
        previous: _EnergyState | None,
        local_now: datetime,
        resolver: ProducerIdResolver,
    ) -> tuple[_EnergyState, EnergyReading, bool, float | None, dict[str, dict]]:
        """Publish one reset between the last confirmed day and the next."""
        today = local_now.date()
        attempt_time = monotonic()
        yesterday = today - timedelta(days=1)
        if previous and attempt_time - previous.last_attempt < CONSUMPTION_INTERVAL_SECONDS:
            # The cutoff can fall between energy polls. Release any buffered
            # readings without an extra cloud request.
            if previous.day == yesterday and local_now.hour >= ROLLOVER_HOUR:
                state, published, is_reset, factor = previous.rollover(today)
                return state, published, is_reset, factor, {}
            return previous, previous.reading, False, previous.gas_calorific_value, {}

        fresh_factor = valid_calorific_value(appliance.get("gasCalorificValue"))
        fresh_sample = await self._async_read_consumption(appliance, today, resolver)
        fresh = fresh_sample.reading
        metadata = dict(fresh_sample.source_metadata)
        # On startup we cannot know whether yesterday has already been counted.
        if previous is None:
            previous = _EnergyState(
                today, EnergyReading(), attempt_time, gas_calorific_value=fresh_factor
            )
        if previous.day == today:
            day_factor = _keep_factor(previous.gas_calorific_value, fresh_factor)
            state = previous.observe(
                fresh, attempt_time, gas_calorific_value=day_factor
            )
            return state, state.reading, False, state.gas_calorific_value, metadata

        current = previous.pending.merge(fresh) if previous.day == yesterday else fresh
        pending_factor = _keep_factor(previous.pending_gas_calorific_value, fresh_factor)
        if previous.day == yesterday and local_now.hour < ROLLOVER_HOUR:
            yesterday_sample = await self._async_read_consumption(
                appliance, yesterday, resolver
            )
            metadata = {**yesterday_sample.source_metadata, **metadata}
            state = previous.observe(
                yesterday_sample.reading,
                attempt_time,
                current,
                pending_gas_calorific_value=pending_factor,
            )
            stable = (
                (state.observed_counters or state.observed_sources)
                and monotonic() - state.unchanged_since >= CONSUMPTION_INTERVAL_SECONDS
            )
            if not (current.has_counters() and stable):
                return state, state.reading, False, state.gas_calorific_value, metadata
        else:
            state = _EnergyState(
                previous.day,
                previous.reading,
                attempt_time,
                current,
                gas_calorific_value=previous.gas_calorific_value,
                pending_gas_calorific_value=pending_factor,
            )

        rolled_state, published, is_reset, factor = state.rollover(today)
        return rolled_state, published, is_reset, factor, metadata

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
                await self._async_update_heating_curve(zone_id)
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

    def get_heating_curve(self, zone_id: str) -> dict | None:
        """Return a shallow copy of the cached heating curve parameters."""
        state = self._heating_curves.get(zone_id)
        return dict(state.data) if state is not None and state.data is not None else None

    def record_heating_curve_write(
        self, zone_id: str, slope: float, base_setpoint: float
    ) -> None:
        """Retain confirmed heating curve values while the cloud catches up."""
        state = self._heating_curves[zone_id]
        updated = dict(state.data) if state.data is not None else {}
        updated["slope"] = slope
        updated["baseSetpoint"] = base_setpoint
        state.data = updated
        now = monotonic()
        state.last_write = now
        state.last_attempt = now
        state.write_seq += 1
        self.async_update_listeners()

    def get_activities(self, zone_id: str) -> list[dict] | None:
        """Return a shallow copy of the cached activity definitions."""
        state = self._activities.get(zone_id)
        return list(state.entries) if state is not None and state.entries is not None else None

    def record_heating_activities_write(
        self, zone_id: str, payload: list[dict[str, int | float]]
    ) -> None:
        """Retain confirmed heating activity temperatures without touching cooling."""
        state = self._activities[zone_id]
        written = {int(item["activityNumber"]): float(item["temperature"]) for item in payload}
        if state.entries is not None:
            state.entries = [
                {**activity, "temperature": written[activity["activityNumber"]]}
                if activity.get("type") == "Heating"
                and activity.get("activityNumber") in written
                else activity
                for activity in state.entries
            ]
        now = monotonic()
        state.last_write = now
        state.last_attempt = now
        state.write_seq += 1
        self.async_update_listeners()

    def has_fresh_dashboard(self) -> bool:
        """Return True only when the latest dashboard poll succeeded cleanly."""
        return self.last_update_success and not self._consecutive_failures

    def get_preheat_value(self, zone_id: str) -> bool | None:
        """Return the confirmed written or reported preheat setting for a zone."""
        written = self._preheat_written.get(zone_id)
        if written is not None:
            return written[0]
        zone = self.items.get(zone_id) or {}
        preheat = zone.get("preHeat")
        enabled = preheat.get("enabled") if isinstance(preheat, dict) else None
        return enabled if isinstance(enabled, bool) else None

    def record_preheat_write(self, enabled_by_zone: dict[str, bool]) -> None:
        """Retain all zones sent in a preheat POST so sibling overlays stay in sync."""
        now = monotonic()
        self._preheat_write_seq += 1
        seq = self._preheat_write_seq
        for zone_id, enabled in enabled_by_zone.items():
            self._preheat_written[zone_id] = (enabled, now, seq)
            zone = self.items.get(zone_id)
            if isinstance(zone, dict):
                preheat = dict(zone["preHeat"]) if isinstance(zone.get("preHeat"), dict) else {}
                preheat["enabled"] = enabled
                zone["preHeat"] = preheat
        self.async_update_listeners()

    def record_holiday_dates_write(
        self, appliance_id: str, start_date: date | None, end_date: date | None
    ) -> None:
        """Retain recently written holiday dates while the cloud updates."""
        start_iso = start_date.isoformat() if start_date is not None else None
        end_iso = end_date.isoformat() if end_date is not None else None
        self._holiday_write_seq += 1
        self._holiday_dates_written[appliance_id] = (
            start_iso,
            end_iso,
            monotonic(),
            self._holiday_write_seq,
        )
        appliance = self.items.get(appliance_id)
        if isinstance(appliance, dict):
            raw = appliance.get("holidaySchedule")
            schedule = dict(raw) if isinstance(raw, dict) else {}
            schedule["startTime"] = (
                f"{start_iso}T00:00:00Z" if start_iso else "0001-01-01T00:00:00Z"
            )
            schedule["endTime"] = (
                f"{end_iso}T00:00:00Z" if end_iso else "0001-01-01T00:00:00Z"
            )
            appliance["holidaySchedule"] = schedule
        self.async_update_listeners()

    async def async_preserve_holiday_zone(self, zone_id: str) -> None:
        """Give an explicit Home Assistant command priority over holiday recovery."""
        if self.on_holiday_zone_command is not None:
            await self.on_holiday_zone_command(zone_id)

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

    def load_producer_ids(self, saved: dict | None) -> None:
        """Load persisted heat-source IDs before the first refresh."""
        self.producer_ids = ProducerIdResolver(saved)
        self._persisted_producer_ids = self.producer_ids.snapshot()

    def appliance_id_for_item(self, item_id: str) -> str | None:
        """Resolve an appliance or heat-source identifier to its appliance ID."""
        if item_id in self.technical_info:
            return item_id
        producer = self.producers.get(item_id)
        if producer is not None:
            return producer["appliance_id"]
        persisted = self.producer_ids.appliance_id_for_source(item_id)
        if persisted in self.technical_info:
            return persisted
        return None

    def latest_completed_day(self) -> date:
        """Return the latest date safe to include in energy history queries."""
        return completed_day_limit(dt_util.now(), ROLLOVER_HOUR)
