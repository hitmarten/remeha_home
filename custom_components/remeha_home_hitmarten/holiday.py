"""Holiday mode parsing and persistent post-holiday zone restoration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
import logging
from math import isfinite

from aiohttp import ClientError, ClientResponseError

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import RemehaHomeAPI
from .const import DOMAIN
from .coordinator import RemehaHomeUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
MAX_RESTORE_ATTEMPTS = 3
RETRY_DELAY = timedelta(seconds=15)


def storage_key(entry: ConfigEntry) -> str:
    """Return the per-entry storage key for saved pre-holiday modes."""
    return f"{DOMAIN}.holiday_modes_{entry.entry_id}"


def parse_holiday_date(raw: object) -> str | None:
    """Return an ISO date string for a holiday timestamp, or None when unset."""
    if not isinstance(raw, str) or not raw:
        return None
    parsed = dt_util.parse_datetime(raw)
    if parsed is None or parsed.year == 1:
        return None
    return parsed.date().isoformat()


def is_holiday_active(appliance: dict) -> bool | None:
    """Return the strict boolean holiday active flag, or None if absent."""
    schedule = appliance.get("holidaySchedule")
    if not isinstance(schedule, dict):
        return None
    active = schedule.get("active")
    return active if isinstance(active, bool) else None


def _snapshot_modes(appliance: dict) -> dict[str, dict]:
    """Capture restorable climate and hot-water modes prior to a holiday."""
    climate_saved: dict[str, dict] = {}
    for zone in appliance.get("climateZones", []):
        zone_id = zone.get("climateZoneId")
        mode = zone.get("zoneMode")
        if not isinstance(zone_id, str) or not isinstance(mode, str):
            continue
        if mode in ("Scheduling", "TemporaryOverride"):
            program = zone.get("activeHeatingClimateTimeProgramNumber")
            if isinstance(program, int) and not isinstance(program, bool):
                climate_saved[zone_id] = {"mode": "Scheduling", "program": program}
        elif mode == "Manual":
            setpoint = zone.get("setPoint")
            if (
                isinstance(setpoint, int | float)
                and not isinstance(setpoint, bool)
                and isfinite(setpoint)
            ):
                climate_saved[zone_id] = {"mode": "Manual", "setpoint": float(setpoint)}

    hot_water_saved: dict[str, dict] = {}
    for zone in appliance.get("hotWaterZones", []):
        zone_id = zone.get("hotWaterZoneId")
        mode = zone.get("dhwZoneMode")
        if not isinstance(zone_id, str) or not isinstance(mode, str):
            continue
        if mode in ("Scheduling", "Boost"):
            hot_water_saved[zone_id] = {"mode": "Scheduling"}
        elif mode == "ContinuousComfort":
            hot_water_saved[zone_id] = {"mode": "ContinuousComfort"}

    return {"climateZones": climate_saved, "hotWaterZones": hot_water_saved}


def _has_saved_zones(saved: dict) -> bool:
    return bool(saved.get("climateZones") or saved.get("hotWaterZones"))


class HolidayModeRestorer:
    """Persist pre-holiday zone modes and restore them with bounded retries."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: RemehaHomeUpdateCoordinator,
        api: RemehaHomeAPI,
    ) -> None:
        """Initialize the restorer for one config entry."""
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._api = api
        self._store: Store[dict] = Store(
            hass, STORAGE_VERSION, storage_key(entry), atomic_writes=True
        )
        self._saved: dict[str, dict] = {}
        self._last_active: dict[str, bool] = {}
        self._last_modes: dict[str, dict] = {}
        self._attempts: dict[str, int] = {}
        self._sent_schedule: dict[str, set[str]] = {}
        self._retry_unsubs: dict[str, Callable[[], None]] = {}
        self._appliance_locks: dict[str, asyncio.Lock] = {}
        self._zone_locks: dict[str, asyncio.Lock] = {}
        self._tasks: set[asyncio.Task] = set()
        self._unloaded = False

    async def async_load(self) -> None:
        """Load persisted pre-holiday modes before the first poll."""
        raw = await self._store.async_load()
        if not isinstance(raw, dict):
            return
        appliances = raw.get("appliances")
        if not isinstance(appliances, dict):
            return
        cleaned: dict[str, dict] = {}
        for appliance_id, entry_data in appliances.items():
            if not isinstance(appliance_id, str) or not isinstance(entry_data, dict):
                continue
            climate = entry_data.get("climateZones")
            hot_water = entry_data.get("hotWaterZones")
            if isinstance(climate, dict) and isinstance(hot_water, dict):
                saved = {"climateZones": dict(climate), "hotWaterZones": dict(hot_water)}
                if _has_saved_zones(saved):
                    cleaned[appliance_id] = saved
        self._saved = cleaned

    async def _async_save(self) -> None:
        """Persist current saved modes without breaking coordinator updates."""
        try:
            await self._store.async_save({"appliances": self._saved})
        except Exception:
            _LOGGER.warning("Could not save pre-holiday zone modes")

    def _cancel_retry(self, appliance_id: str) -> None:
        unsub = self._retry_unsubs.pop(appliance_id, None)
        if unsub is not None:
            unsub()

    def _schedule_task(self, coro) -> None:
        if self._unloaded:
            coro.close()
            return
        task = self._hass.async_create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _schedule_retry(self, appliance_id: str) -> None:
        if self._unloaded or appliance_id in self._retry_unsubs:
            return

        @callback
        def _retry_due(_now) -> None:
            self._retry_unsubs.pop(appliance_id, None)
            self._schedule_task(self._async_refresh_and_restore(appliance_id))

        self._retry_unsubs[appliance_id] = async_call_later(
            self._hass, RETRY_DELAY.total_seconds(), _retry_due
        )

    @callback
    def handle_unload(self) -> None:
        """Cancel scheduled retry callbacks and prevent new tasks on unload."""
        self._unloaded = True
        for unsub in list(self._retry_unsubs.values()):
            unsub()
        self._retry_unsubs.clear()

    @callback
    def handle_coordinator_update(self) -> None:
        """React to holiday transitions using only fresh dashboard snapshots."""
        if self._unloaded or not self._coordinator.has_fresh_dashboard():
            return
        for appliance in (self._coordinator.data or {}).get("appliances", []):
            appliance_id = appliance.get("applianceId")
            if not isinstance(appliance_id, str):
                continue
            active = is_holiday_active(appliance)
            if active is None:
                continue
            previous_active = self._last_active.get(appliance_id)
            self._last_active[appliance_id] = active

            if active:
                self._cancel_retry(appliance_id)
                self._attempts.pop(appliance_id, None)
                self._sent_schedule.pop(appliance_id, None)
                if previous_active is False and appliance_id not in self._saved:
                    snapshot = self._last_modes.get(appliance_id)
                    if snapshot and _has_saved_zones(snapshot):
                        self._saved[appliance_id] = snapshot
                        self._schedule_task(self._async_save())
            elif appliance_id in self._saved:
                if appliance_id not in self._retry_unsubs:
                    self._schedule_task(self._async_restore_appliance(appliance_id))
            else:
                self._last_modes[appliance_id] = _snapshot_modes(appliance)

    async def async_preserve_zone(self, zone_id: str) -> None:
        """Exclude a zone from pending holiday recovery after an explicit HA command."""
        lock = self._zone_locks.setdefault(zone_id, asyncio.Lock())
        async with lock:
            changed = False
            for appliance_id in list(self._saved):
                modes = self._saved[appliance_id]
                for group in ("climateZones", "hotWaterZones"):
                    if zone_id in modes[group]:
                        del modes[group][zone_id]
                        changed = True
                if not _has_saved_zones(modes):
                    del self._saved[appliance_id]
                    self._cancel_retry(appliance_id)
                    self._attempts.pop(appliance_id, None)
                    self._sent_schedule.pop(appliance_id, None)
            if changed:
                await self._async_save()

    async def _async_refresh_and_restore(self, appliance_id: str) -> None:
        """Refresh the dashboard before checking whether zones need another attempt."""
        if self._unloaded or appliance_id not in self._saved:
            return
        try:
            await self._coordinator.async_refresh()
        except Exception:
            _LOGGER.warning("Could not refresh before retrying holiday restoration")
        if self._unloaded or appliance_id not in self._saved:
            return
        if not self._coordinator.has_fresh_dashboard():
            self._handle_retry_or_give_up(appliance_id)
            return
        await self._async_restore_appliance(appliance_id)

    def _find_appliance(self, appliance_id: str) -> dict | None:
        for appliance in (self._coordinator.data or {}).get("appliances", []):
            if appliance.get("applianceId") == appliance_id:
                return appliance
        return None

    def _handle_retry_or_give_up(self, appliance_id: str) -> bool:
        """Return True if another retry was scheduled, False when attempts are exhausted."""
        if self._attempts.get(appliance_id, 0) < MAX_RESTORE_ATTEMPTS:
            self._schedule_retry(appliance_id)
            return True
        _LOGGER.warning("Could not restore all zones after holiday mode ended")
        self._saved.pop(appliance_id, None)
        self._attempts.pop(appliance_id, None)
        self._sent_schedule.pop(appliance_id, None)
        self._cancel_retry(appliance_id)
        return False

    async def _async_restore_appliance(self, appliance_id: str) -> None:
        """Restore saved zones still stuck in frost protection or off."""
        lock = self._appliance_locks.setdefault(appliance_id, asyncio.Lock())
        async with lock:
            saved = self._saved.get(appliance_id)
            if saved is None or self._unloaded:
                return
            appliance = self._find_appliance(appliance_id)
            if appliance is None or is_holiday_active(appliance) is not False:
                return

            attempts = self._attempts.get(appliance_id, 0)
            if attempts >= MAX_RESTORE_ATTEMPTS:
                self._handle_retry_or_give_up(appliance_id)
                await self._async_save()
                return

            sent_schedule = self._sent_schedule.setdefault(appliance_id, set())
            climate_by_id = {
                zone["climateZoneId"]: zone for zone in appliance.get("climateZones", [])
            }
            hot_water_by_id = {
                zone["hotWaterZoneId"]: zone for zone in appliance.get("hotWaterZones", [])
            }

            dirty = False
            needs_followup = False
            attempt_sent = False

            for zone_id, target in list(saved["climateZones"].items()):
                zone_lock = self._zone_locks.setdefault(zone_id, asyncio.Lock())
                async with zone_lock:
                    if zone_id not in saved["climateZones"]:
                        continue
                    zone = climate_by_id.get(zone_id)
                    if zone is None:
                        needs_followup = True
                        continue
                    current = zone.get("zoneMode")
                    target_mode = target.get("mode")
                    if target_mode == "Scheduling":
                        if current == "Scheduling" and zone_id in sent_schedule:
                            del saved["climateZones"][zone_id]
                            dirty = True
                            continue
                        if current not in ("FrostProtection", "Scheduling"):
                            del saved["climateZones"][zone_id]
                            dirty = True
                            continue
                        program = target.get("program")
                        if not isinstance(program, int) or isinstance(program, bool):
                            del saved["climateZones"][zone_id]
                            dirty = True
                            continue
                        attempt_sent = True
                        if await self._async_call_restore(
                            self._api.async_set_schedule(zone_id, program)
                        ):
                            sent_schedule.add(zone_id)
                        needs_followup = True
                    elif target_mode == "Manual":
                        if current != "FrostProtection":
                            del saved["climateZones"][zone_id]
                            dirty = True
                            continue
                        setpoint = target.get("setpoint")
                        if not isinstance(setpoint, int | float) or isinstance(setpoint, bool):
                            del saved["climateZones"][zone_id]
                            dirty = True
                            continue
                        attempt_sent = True
                        await self._async_call_restore(
                            self._api.async_set_manual(zone_id, float(setpoint))
                        )
                        needs_followup = True
                    else:
                        del saved["climateZones"][zone_id]
                        dirty = True

            for zone_id, target in list(saved["hotWaterZones"].items()):
                zone_lock = self._zone_locks.setdefault(zone_id, asyncio.Lock())
                async with zone_lock:
                    if zone_id not in saved["hotWaterZones"]:
                        continue
                    zone = hot_water_by_id.get(zone_id)
                    if zone is None:
                        needs_followup = True
                        continue
                    if zone.get("dhwZoneMode") != "Off":
                        del saved["hotWaterZones"][zone_id]
                        dirty = True
                        continue
                    endpoint = {
                        "Scheduling": "schedule",
                        "ContinuousComfort": "continuous-comfort",
                    }.get(target.get("mode"))
                    if endpoint is None:
                        del saved["hotWaterZones"][zone_id]
                        dirty = True
                        continue
                    attempt_sent = True
                    await self._async_call_restore(
                        self._api.async_set_hot_water_mode(zone_id, endpoint)
                    )
                    needs_followup = True

            if attempt_sent:
                self._attempts[appliance_id] = attempts + 1

            if not _has_saved_zones(saved):
                self._saved.pop(appliance_id, None)
                self._attempts.pop(appliance_id, None)
                self._sent_schedule.pop(appliance_id, None)
                self._cancel_retry(appliance_id)
                dirty = True
            elif needs_followup:
                if not self._handle_retry_or_give_up(appliance_id):
                    dirty = True

            if dirty:
                await self._async_save()

    async def _async_call_restore(self, awaitable) -> bool:
        """Run one restore API call, triggering reauth on 401 and isolating other errors."""
        try:
            await awaitable
        except ConfigEntryAuthFailed:
            self._entry.async_start_reauth(self._hass)
            return False
        except ClientResponseError as err:
            if err.status == 401:
                self._entry.async_start_reauth(self._hass)
            _LOGGER.warning("Holiday restore request returned HTTP %s", err.status)
            return False
        except (ClientError, TimeoutError):
            _LOGGER.warning("Holiday restore request failed")
            return False
        return True
