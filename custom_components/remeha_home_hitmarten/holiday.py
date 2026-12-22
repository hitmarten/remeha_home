"""Holiday mode parsing and persistent post-holiday zone restoration."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import logging
from math import isfinite
from typing import TYPE_CHECKING

from aiohttp import ClientResponseError

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import RemehaHomeAPI
from .const import DOMAIN

if TYPE_CHECKING:
    from .coordinator import RemehaHomeUpdateCoordinator

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
MAX_RESTORE_ATTEMPTS = 3
RETRY_DELAY = timedelta(seconds=15)
RESTORE_TIMEOUT_SECONDS = 30

CLIMATE_ZONES = "climateZones"
HOT_WATER_ZONES = "hotWaterZones"
ZONE_ID_KEYS = {CLIMATE_ZONES: "climateZoneId", HOT_WATER_ZONES: "hotWaterZoneId"}
ZONE_MODE_KEYS = {CLIMATE_ZONES: "zoneMode", HOT_WATER_ZONES: "dhwZoneMode"}
CLIMATE_PROGRAM_KEY = "activeHeatingClimateTimeProgramNumber"
HOT_WATER_ENDPOINTS = {
    "Scheduling": "schedule",
    "ContinuousComfort": "continuous-comfort",
}

# Saved modes by zone group and zone ID, as written to storage.
ZoneTargets = dict[str, dict[str, dict]]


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


def _is_program(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_setpoint(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool) and isfinite(value)


def _climate_target(zone: dict) -> dict | None:
    """Return the climate mode to restore, treating an override as its clock program."""
    mode = zone.get("zoneMode")
    if mode in ("Scheduling", "TemporaryOverride"):
        program = zone.get(CLIMATE_PROGRAM_KEY)
        return {"mode": "Scheduling", "program": program} if _is_program(program) else None
    if mode == "Manual" and _is_setpoint(setpoint := zone.get("setPoint")):
        return {"mode": "Manual", "setpoint": float(setpoint)}
    return None


def _hot_water_target(zone: dict) -> dict | None:
    """Return the hot water mode to restore, treating a boost as its schedule."""
    mode = zone.get("dhwZoneMode")
    if mode in ("Scheduling", "Boost"):
        return {"mode": "Scheduling"}
    return {"mode": mode} if mode == "ContinuousComfort" else None


def _snapshot_targets(appliance: dict) -> ZoneTargets:
    """Capture the restorable zone modes of an appliance that is not on holiday."""
    targets: ZoneTargets = {}
    for group, read_target in (
        (CLIMATE_ZONES, _climate_target),
        (HOT_WATER_ZONES, _hot_water_target),
    ):
        targets[group] = {
            zone[ZONE_ID_KEYS[group]]: target
            for zone in appliance.get(group, [])
            if (target := read_target(zone)) is not None
        }
    return targets


def _is_valid_target(group: str, target: object) -> bool:
    """Check a stored target before it can be sent to the appliance."""
    if not isinstance(target, dict):
        return False
    mode = target.get("mode")
    if group == HOT_WATER_ZONES:
        return isinstance(mode, str) and mode in HOT_WATER_ENDPOINTS
    if mode == "Scheduling":
        return _is_program(target.get("program"))
    return mode == "Manual" and _is_setpoint(target.get("setpoint"))


def _load_targets(raw: object) -> ZoneTargets:
    """Keep the usable zones of one stored appliance."""
    targets: ZoneTargets = {}
    for group in ZONE_ID_KEYS:
        zones = raw.get(group) if isinstance(raw, dict) else None
        targets[group] = {
            zone_id: target
            for zone_id, target in (zones if isinstance(zones, dict) else {}).items()
            if isinstance(zone_id, str) and _is_valid_target(group, target)
        }
    return targets


def _needs_restore(group: str, zone: dict, target: dict, already_sent: bool) -> bool:
    """Return whether the holiday mode lingers, leaving any other mode untouched."""
    if group == HOT_WATER_ZONES:
        return zone["dhwZoneMode"] == "Off"
    if zone["zoneMode"] == "Scheduling" and target["mode"] == "Scheduling":
        # The frost protection setpoint can outlast the holiday, so send the clock
        # program once more unless another program was selected in the meantime.
        return not already_sent and zone.get(CLIMATE_PROGRAM_KEY) in (None, target["program"])
    return zone["zoneMode"] == "FrostProtection"


@dataclass
class _Recovery:
    """Track the pending zones of one appliance from holiday start to restoration."""

    targets: ZoneTargets
    attempts: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    sent: set[str] = field(default_factory=set)
    running: bool = False
    cancel_retry: Callable[[], None] | None = None

    def zones(self) -> list[tuple[str, str]]:
        """List the pending zones, so that they can be dropped while iterating."""
        return [(group, zone_id) for group, zones in self.targets.items() for zone_id in zones]

    def stop_retry(self) -> None:
        """Cancel the next scheduled check, if any."""
        if self.cancel_retry is not None:
            self.cancel_retry()
            self.cancel_retry = None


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
        self._recoveries: dict[str, _Recovery] = {}
        self._last_active: dict[str, bool] = {}
        self._last_targets: dict[str, ZoneTargets] = {}
        self._zone_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        # Set on unload, or on a rejected token until reauthentication reloads the entry.
        self._stopped = False

    async def async_load(self) -> None:
        """Load persisted pre-holiday modes before the first poll."""
        try:
            raw = await self._store.async_load()
        except Exception:
            # Losing saved modes must not keep the thermostat from loading.
            _LOGGER.warning("Could not load pre-holiday zone modes")
            return
        appliances = raw.get("appliances") if isinstance(raw, dict) else None
        if not isinstance(appliances, dict):
            return
        for appliance_id, stored in appliances.items():
            recovery = _Recovery(_load_targets(stored))
            if recovery.zones():
                self._recoveries[appliance_id] = recovery

    async def _async_save(self) -> None:
        """Persist the pending zones without breaking coordinator updates."""
        # The store serializes in another thread, so give it its own copy.
        appliances = {
            appliance_id: deepcopy(recovery.targets)
            for appliance_id, recovery in self._recoveries.items()
        }
        try:
            await self._store.async_save({"appliances": appliances})
        except Exception:
            _LOGGER.warning("Could not save pre-holiday zone modes")

    @callback
    def _schedule_save(self) -> None:
        """Save in a task that finishes before the entry can be loaded again."""
        self._entry.async_create_task(
            self._hass, self._async_save(), "remeha_home save holiday modes"
        )

    @callback
    def handle_unload(self) -> None:
        """Cancel scheduled checks. Home Assistant cancels a check in progress."""
        self._stopped = True
        for recovery in self._recoveries.values():
            recovery.stop_retry()

    @callback
    def handle_coordinator_update(self) -> None:
        """React to holiday transitions using only fresh dashboard snapshots."""
        if not self._coordinator.has_fresh_dashboard():
            return
        for appliance in (self._coordinator.data or {}).get("appliances", []):
            appliance_id = appliance["applianceId"]
            active = is_holiday_active(appliance)
            if active is None:
                continue
            was_active = self._last_active.get(appliance_id)
            self._last_active[appliance_id] = active
            if active:
                if not was_active:
                    self._begin_holiday(appliance_id)
                continue
            self._last_targets[appliance_id] = _snapshot_targets(appliance)
            recovery = self._recoveries.get(appliance_id)
            if recovery is not None and recovery.cancel_retry is None:
                self._start_check(appliance_id, recovery)

    @callback
    def _begin_holiday(self, appliance_id: str) -> None:
        """Save the modes from the last poll before the holiday."""
        previous = self._recoveries.get(appliance_id)
        targets = self._last_targets.pop(appliance_id, {})
        if previous is not None:
            previous.stop_retry()
            # Zones that are still recovering show the holiday mode, not their own.
            targets = {
                group: {**targets.get(group, {}), **previous.targets[group]}
                for group in ZONE_ID_KEYS
            }
        # A new object also makes a check in progress abandon the old one.
        recovery = _Recovery(targets)
        if recovery.zones():
            self._recoveries[appliance_id] = recovery
            if previous is None or previous.targets != targets:
                self._schedule_save()

    @callback
    def _start_check(self, appliance_id: str, recovery: _Recovery, refresh: bool = False) -> None:
        """Run at most one check per appliance, cancelled when the entry unloads."""
        if self._stopped or recovery.running:
            return
        # Set this first: a refresh notifies handle_coordinator_update again.
        recovery.running = True
        self._entry.async_create_background_task(
            self._hass,
            self._async_check(appliance_id, recovery, refresh),
            "remeha_home restore holiday modes",
        )

    async def _async_check(self, appliance_id: str, recovery: _Recovery, refresh: bool) -> None:
        """Check every pending zone once and plan the next check if any remain."""
        try:
            if refresh:
                await self._coordinator.async_refresh()
            await self._async_restore_zones(appliance_id, recovery)
        finally:
            recovery.running = False
        # Without a fresh dashboard, the next successful poll starts a new check.
        if recovery.zones() and self._can_restore(appliance_id, recovery):
            self._schedule_retry(appliance_id, recovery)

    @callback
    def _schedule_retry(self, appliance_id: str, recovery: _Recovery) -> None:
        @callback
        def _retry_due(_now: datetime) -> None:
            recovery.cancel_retry = None
            self._start_check(appliance_id, recovery, refresh=True)

        recovery.cancel_retry = async_call_later(
            self._hass, RETRY_DELAY.total_seconds(), _retry_due
        )

    def _find_appliance(self, appliance_id: str) -> dict:
        for appliance in (self._coordinator.data or {}).get("appliances", []):
            if appliance["applianceId"] == appliance_id:
                return appliance
        return {}

    def _find_zone(self, appliance_id: str, group: str, zone_id: str) -> dict | None:
        """Return a zone from the latest dashboard if it reports a mode."""
        for zone in self._find_appliance(appliance_id).get(group, []):
            if zone[ZONE_ID_KEYS[group]] == zone_id and zone.get(ZONE_MODE_KEYS[group]):
                return zone
        return None

    def _can_restore(self, appliance_id: str, recovery: _Recovery) -> bool:
        """Check the live state, which can change during every request."""
        return (
            not self._stopped
            and self._recoveries.get(appliance_id) is recovery
            and self._coordinator.has_fresh_dashboard()
            and is_holiday_active(self._find_appliance(appliance_id)) is False
        )

    async def _async_restore_zones(self, appliance_id: str, recovery: _Recovery) -> None:
        """Restore the zones that still show the holiday mode and drop the others."""
        changed = False
        gave_up = False
        for group, zone_id in recovery.zones():
            async with self._zone_locks[zone_id]:
                if not self._can_restore(appliance_id, recovery):
                    break
                target = recovery.targets[group].get(zone_id)
                if target is None:
                    # A command from Home Assistant took over while this waited.
                    continue
                zone = self._find_zone(appliance_id, group, zone_id)
                if zone is not None and not _needs_restore(
                    group, zone, target, zone_id in recovery.sent
                ):
                    del recovery.targets[group][zone_id]
                    changed = True
                elif recovery.attempts[zone_id] >= MAX_RESTORE_ATTEMPTS:
                    del recovery.targets[group][zone_id]
                    changed = gave_up = True
                else:
                    # A zone missing from the dashboard also uses up its attempts.
                    recovery.attempts[zone_id] += 1
                    if zone is not None and await self._async_send(group, zone_id, target):
                        recovery.sent.add(zone_id)
        if gave_up:
            _LOGGER.warning("Could not restore all zones after holiday mode ended")
        if changed:
            self._forget_if_done(appliance_id, recovery)
            self._schedule_save()

    @callback
    def _forget_if_done(self, appliance_id: str, recovery: _Recovery) -> None:
        if not recovery.zones() and self._recoveries.get(appliance_id) is recovery:
            recovery.stop_retry()
            del self._recoveries[appliance_id]

    async def _async_send(self, group: str, zone_id: str, target: dict) -> bool:
        """Send one saved mode, keeping cloud error details out of the log."""
        try:
            # Commands from Home Assistant for this zone wait for this request.
            async with asyncio.timeout(RESTORE_TIMEOUT_SECONDS):
                await self._restore_request(group, zone_id, target)
        except ConfigEntryAuthFailed:
            self._stop_for_reauth()
        except ClientResponseError as err:
            if err.status == 401:
                self._stop_for_reauth()
            else:
                _LOGGER.warning("Holiday restore request returned HTTP %s", err.status)
        except Exception:
            _LOGGER.warning("Holiday restore request failed")
        else:
            return True
        return False

    def _restore_request(
        self, group: str, zone_id: str, target: dict
    ) -> Coroutine[None, None, None]:
        if group == HOT_WATER_ZONES:
            return self._api.async_set_hot_water_mode(
                zone_id, HOT_WATER_ENDPOINTS[target["mode"]]
            )
        if target["mode"] == "Manual":
            return self._api.async_set_manual(zone_id, target["setpoint"])
        return self._api.async_set_schedule(zone_id, target["program"])

    @callback
    def _stop_for_reauth(self) -> None:
        """Keep the saved modes until reauthentication reloads the entry."""
        self._stopped = True
        self._entry.async_start_reauth(self._hass)

    @asynccontextmanager
    async def zone_command(self, zone_id: str) -> AsyncIterator[None]:
        """Hold back recovery during a Home Assistant command and drop it on success."""
        async with self._zone_locks[zone_id]:
            yield
            changed = False
            for appliance_id, recovery in list(self._recoveries.items()):
                for zones in recovery.targets.values():
                    if zones.pop(zone_id, None) is not None:
                        changed = True
                self._forget_if_done(appliance_id, recovery)
            if changed:
                await self._async_save()
