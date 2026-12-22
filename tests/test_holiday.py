"""Verify holiday mode monitoring, actions, persistence, and zone restoration."""

import asyncio
from copy import deepcopy
from datetime import UTC, date, datetime
from unittest import TestCase
from unittest.mock import patch

from aiohttp import ClientResponseError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import entity_registry
from homeassistant.helpers.storage import Store

from custom_components.remeha_home_hitmarten.const import DOMAIN
from custom_components.remeha_home_hitmarten.holiday import (
    MAX_RESTORE_ATTEMPTS,
    RETRY_DELAY,
    STORAGE_VERSION,
    is_holiday_active,
    parse_holiday_date,
    storage_key,
)
from remeha_fixtures import (
    CLOUD_ERROR_MARKER,
    HomeAssistantTestCase,
    cloud_response_error,
    load_fixture,
    make_config_entry,
)

APPLIANCE_ID = "test-appliance"
CLIMATE_ZONE_ID = "test-climate-zone"
HOT_WATER_ZONE_ID = "test-hot-water-zone"
UNSET_START = "0001-01-01T00:00:00Z"
UNSET_END = "0001-01-01T00:00:01Z"


class HolidayHelperTest(TestCase):
    """Test pure parsing helpers for holiday schedule fields."""

    def test_parse_holiday_date_and_active(self) -> None:
        """Year-1 timestamps mean unset; active requires a strict boolean."""
        self.assertIsNone(parse_holiday_date(None))
        self.assertIsNone(parse_holiday_date(UNSET_START))
        self.assertEqual(parse_holiday_date("2026-07-01T00:00:01Z"), "2026-07-01")
        self.assertIsNone(is_holiday_active({}))
        self.assertIsNone(is_holiday_active({"holidaySchedule": {"active": 1}}))
        self.assertIs(is_holiday_active({"holidaySchedule": {"active": True}}), True)
        self.assertIs(is_holiday_active({"holidaySchedule": {"active": False}}), False)


class HolidayTestCase(HomeAssistantTestCase):
    """Set up a holiday-capable appliance with controllable time and retries."""

    async def asyncSetUp(self) -> None:
        """Replace the retry timer so that tests decide when it fires."""
        await super().asyncSetUp()
        self.now = datetime(2026, 7, 1, 22, 30, tzinfo=UTC)
        clock = self.enterContext(patch(f"custom_components.{DOMAIN}.binary_sensor.dt_util"))
        clock.utcnow.side_effect = lambda: self.now
        self.timers = []
        self.enterContext(
            patch(
                f"custom_components.{DOMAIN}.holiday.async_call_later",
                side_effect=self._call_later,
            )
        )
        self.dashboard = load_fixture("dashboard.json")
        self.appliance = self.dashboard["appliances"][0]
        self.climate = self.appliance["climateZones"][0]
        self.hot_water = self.appliance["hotWaterZones"][0]
        self.hot_water.update(load_fixture("hot_water_zones.json")["tank"])
        self._set_holiday(False)
        self.api.async_get_dashboard.side_effect = lambda: deepcopy(self.dashboard)
        self.registry = entity_registry.async_get(self.hass)

    def _call_later(self, _hass, delay, action):
        self.assertEqual(delay, RETRY_DELAY.total_seconds())
        self.timers.append(action)
        return lambda: self.timers.remove(action)

    async def _settle(self) -> None:
        await self.hass.async_block_till_done(wait_background_tasks=True)

    async def _setup(self):
        entry = make_config_entry("Test Home", minor_version=2)
        self.store = Store(self.hass, STORAGE_VERSION, storage_key(entry), atomic_writes=True)
        await self.hass.config_entries.async_add(entry)
        await self._loaded(entry)
        return entry

    async def _loaded(self, entry) -> None:
        await self._settle()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]

    async def _reload(self, entry) -> None:
        await self.hass.config_entries.async_reload(entry.entry_id)
        await self._loaded(entry)

    async def _poll(self) -> None:
        await self.coordinator.async_refresh()
        await self._settle()

    async def _tick(self) -> None:
        """Fire the only pending retry timer."""
        self.assertEqual(len(self.timers), 1)
        self.timers.pop()(self.now)
        await self._settle()

    async def _saved(self) -> dict | None:
        stored = await self.store.async_load()
        return stored["appliances"].get(APPLIANCE_ID) if stored else None

    def _entity(self, domain: str, suffix: str) -> str | None:
        return self.registry.async_get_entity_id(domain, DOMAIN, f"{DOMAIN}_{suffix}")

    @property
    def holiday(self) -> str | None:
        """Return the entity ID of the Holiday Mode sensor."""
        return self._entity("binary_sensor", f"{APPLIANCE_ID}_holiday_mode")

    async def _call(self, domain: str, service: str, entity_id: str, **data) -> None:
        await self.hass.services.async_call(
            domain, service, {ATTR_ENTITY_ID: entity_id, **data}, blocking=True
        )

    def _set_holiday(self, active: bool, start: str = UNSET_START, end: str = UNSET_END) -> None:
        self.appliance["holidaySchedule"] = {"startTime": start, "endTime": end, "active": active}

    async def _start_holiday(self) -> None:
        """Let the appliance switch to its holiday modes and poll it."""
        self.climate["zoneMode"] = "FrostProtection"
        self.hot_water["dhwZoneMode"] = "Off"
        self._set_holiday(True, "2026-07-01T00:00:01Z", "2026-07-10T00:00:01Z")
        await self._poll()

    async def _end_holiday(self) -> None:
        """End the holiday while the zones still show the holiday modes."""
        self._set_holiday(False)
        await self._poll()


class HolidaySensorTest(HolidayTestCase):
    """Test the holiday sensor and its scheduling actions."""

    async def _set(self, start: str, end: str) -> None:
        await self._call(
            DOMAIN, "set_holiday_mode", self.holiday, start_date=start, end_date=end
        )

    def _dates(self) -> tuple[str | None, str | None]:
        attributes = self.hass.states.get(self.holiday).attributes
        return attributes["start_date"], attributes["end_date"]

    async def test_date_validation_uses_utc(self) -> None:
        """Reject reversed ranges and holidays that already ended at midnight UTC."""
        await self._setup()
        for start, end, expected_key in (
            ("2026-07-10", "2026-07-10", "holiday_invalid_range"),
            ("2026-07-10", "2026-07-05", "holiday_invalid_range"),
            ("2026-06-20", "2026-07-01", "holiday_end_in_past"),
        ):
            with self.subTest(start=start, end=end):
                with self.assertRaises(ServiceValidationError) as err:
                    await self._set(start, end)
                self.assertEqual(err.exception.translation_key, expected_key)
        self.api.async_set_holiday_schedule.assert_not_awaited()

        # It is already July 2 in Amsterdam, but this holiday lasts another 90 minutes.
        await self._set("2026-06-20", "2026-07-02")
        self.api.async_set_holiday_schedule.assert_awaited_once_with(
            APPLIANCE_ID, date(2026, 6, 20), date(2026, 7, 2)
        )

    async def test_dates_follow_actions_until_the_dashboard_catches_up(self) -> None:
        """Show written dates at once, but stop trusting them after two minutes."""
        await self._setup()
        self.assertEqual(self.hass.states.get(self.holiday).state, STATE_OFF)
        self.assertEqual(self._dates(), (None, None))

        await self._set("2026-07-05", "2026-07-12")
        self.assertEqual(self.hass.states.get(self.holiday).state, STATE_OFF)
        self.assertEqual(self._dates(), ("2026-07-05", "2026-07-12"))

        self._set_holiday(False, "2026-07-05T00:00:01Z", "2026-07-12T00:00:01Z")
        await self._call(DOMAIN, "cancel_holiday_mode", self.holiday)
        self.api.async_cancel_holiday_schedule.assert_awaited_once_with(APPLIANCE_ID)
        self.assertEqual(self._dates(), (None, None))
        await self._poll()
        self.assertEqual(self._dates(), (None, None))

        with patch(f"custom_components.{DOMAIN}.coordinator.HOLIDAY_SETTLE_SECONDS", 0):
            await self._poll()
        self.assertEqual(self._dates(), ("2026-07-05", "2026-07-12"))

    async def test_rejected_actions_are_redacted_and_keep_the_dates(self) -> None:
        """Start reauthentication only for HTTP 401 and never log cloud details."""
        entry = await self._setup()
        for name, call in (
            ("async_set_holiday_schedule", lambda: self._set("2026-07-05", "2026-07-12")),
            (
                "async_cancel_holiday_schedule",
                lambda: self._call(DOMAIN, "cancel_holiday_mode", self.holiday),
            ),
        ):
            for error, reauths in (
                (cloud_response_error(401), 1),
                (ConfigEntryAuthFailed(CLOUD_ERROR_MARKER), 1),
                (cloud_response_error(500), 0),
                (TimeoutError(CLOUD_ERROR_MARKER), 0),
            ):
                with self.subTest(name=name, error=type(error), reauths=reauths):
                    getattr(self.api, name).side_effect = error
                    with (
                        patch.object(entry, "async_start_reauth") as start_reauth,
                        self.assertLogs(f"custom_components.{DOMAIN}", "WARNING") as logs,
                        self.assertRaises(HomeAssistantError) as raised,
                    ):
                        await call()
                    self.assertEqual(start_reauth.call_count, reauths)
                    self.assertEqual(raised.exception.translation_key, "holiday_request_failed")
                    output = "\n".join(logs.output)
                    self.assertNotIn(CLOUD_ERROR_MARKER, output)
                    self.assertNotIn(APPLIANCE_ID, output)
                    self.assertEqual(self._dates(), (None, None))

    async def test_overlapping_actions_are_sent_in_order(self) -> None:
        """Cancel only after a pending schedule request, so its dates cannot win."""
        await self._setup()
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_schedule(*_args) -> None:
            started.set()
            await release.wait()

        self.api.async_set_holiday_schedule.side_effect = slow_schedule
        schedule = asyncio.create_task(self._set("2026-07-05", "2026-07-12"))
        await started.wait()
        cancel = asyncio.create_task(self._call(DOMAIN, "cancel_holiday_mode", self.holiday))
        for _ in range(5):
            await asyncio.sleep(0)
        self.api.async_cancel_holiday_schedule.assert_not_awaited()
        release.set()
        await asyncio.gather(schedule, cancel)
        self.api.async_cancel_holiday_schedule.assert_awaited_once()
        self.assertEqual(self._dates(), (None, None))

    async def test_actions_skip_other_binary_sensors(self) -> None:
        """Refuse another sensor by name, and ignore it when a device is targeted."""
        await self._setup()
        other = self._entity("binary_sensor", f"{APPLIANCE_ID}_waterPressureOK")
        self.assertIsNotNone(other)
        with self.assertRaises(ServiceValidationError):
            await self._call(DOMAIN, "cancel_holiday_mode", other)
        self.api.async_cancel_holiday_schedule.assert_not_awaited()

        device_id = self.registry.async_get(self.holiday).device_id
        self.assertEqual(self.registry.async_get(other).device_id, device_id)
        await self.hass.services.async_call(
            DOMAIN, "cancel_holiday_mode", {"device_id": device_id}, blocking=True
        )
        self.api.async_cancel_holiday_schedule.assert_awaited_once_with(APPLIANCE_ID)

    async def test_sensor_requires_a_reported_boolean(self) -> None:
        """Add the sensor once it is reported and make it unavailable without a value."""
        del self.appliance["holidaySchedule"]
        await self._setup()
        self.assertIsNone(self.holiday)

        self._set_holiday(True)
        await self._poll()
        self.assertEqual(self.hass.states.get(self.holiday).state, STATE_ON)

        self.appliance["holidaySchedule"]["active"] = None
        await self._poll()
        self.assertEqual(self.hass.states.get(self.holiday).state, STATE_UNAVAILABLE)


class HolidayRestoreTest(HolidayTestCase):
    """Test persistence, restoration, manual intervention, and retries."""

    async def test_expiration_after_restart_restores_schedules(self) -> None:
        """Keep the modes across a reload and send a resumed clock program once more."""
        entry = await self._setup()
        await self._start_holiday()
        self.assertEqual(self.hass.states.get(self.holiday).state, STATE_ON)
        self.assertEqual(
            await self._saved(),
            {
                "climateZones": {CLIMATE_ZONE_ID: {"mode": "Scheduling", "program": 1}},
                "hotWaterZones": {HOT_WATER_ZONE_ID: {"mode": "Scheduling"}},
            },
        )
        await self._reload(entry)
        await self._poll()
        self.api.async_set_schedule.assert_not_awaited()

        self.climate["zoneMode"] = "Scheduling"
        await self._end_holiday()
        self.api.async_set_schedule.assert_awaited_once_with(CLIMATE_ZONE_ID, 1)
        self.api.async_set_hot_water_mode.assert_awaited_once_with(HOT_WATER_ZONE_ID, "schedule")

        # The next check finds both zones restored and forgets them.
        self.hot_water["dhwZoneMode"] = "Scheduling"
        await self._tick()
        await self._poll()
        self.api.async_set_schedule.assert_awaited_once()
        self.api.async_set_hot_water_mode.assert_awaited_once()
        self.assertEqual(self.timers, [])
        self.assertIsNone(await self._saved())

    async def test_entry_removal_deletes_saved_modes(self) -> None:
        """Remove the storage file together with the config entry."""
        entry = await self._setup()
        await self._start_holiday()
        self.assertIsNotNone(await self._saved())
        await self.hass.config_entries.async_remove(entry.entry_id)
        await self._settle()
        self.assertIsNone(await self.store.async_load())

    async def test_cancellation_restores_manual_and_comfort(self) -> None:
        """Restore the saved manual setpoint and comfort after cancelling a holiday."""
        self.climate.update(zoneMode="Manual", setPoint=20.5)
        self.hot_water["dhwZoneMode"] = "ContinuousComfort"
        await self._setup()
        self.climate["setPoint"] = 6.0
        await self._start_holiday()

        self.api.async_cancel_holiday_schedule.side_effect = lambda _: self._set_holiday(False)
        await self._call(DOMAIN, "cancel_holiday_mode", self.holiday)
        await self._poll()
        self.api.async_set_manual.assert_awaited_once_with(CLIMATE_ZONE_ID, 20.5)
        self.api.async_set_hot_water_mode.assert_awaited_once_with(
            HOT_WATER_ZONE_ID, "continuous-comfort"
        )

    async def test_temporary_modes_restore_their_schedule(self) -> None:
        """Save an override and a boost as the schedules they interrupt."""
        self.climate["zoneMode"] = "TemporaryOverride"
        self.hot_water["dhwZoneMode"] = "Boost"
        await self._setup()
        await self._start_holiday()
        await self._end_holiday()
        self.api.async_set_schedule.assert_awaited_once_with(CLIMATE_ZONE_ID, 1)
        self.api.async_set_hot_water_mode.assert_awaited_once_with(HOT_WATER_ZONE_ID, "schedule")

    async def test_app_changes_are_kept(self) -> None:
        """Leave another mode or another clock program chosen in the app alone."""
        for changes in (
            {"zoneMode": "Manual"},
            {"zoneMode": "Scheduling", "activeHeatingClimateTimeProgramNumber": 2},
        ):
            with self.subTest(changes=changes):
                self.climate.update(
                    zoneMode="Scheduling", activeHeatingClimateTimeProgramNumber=1
                )
                self.hot_water["dhwZoneMode"] = "Scheduling"
                entry = await self._setup()
                await self._start_holiday()
                self.climate.update(changes)
                self.hot_water["dhwZoneMode"] = "ContinuousComfort"
                await self._end_holiday()
                self.api.async_set_schedule.assert_not_awaited()
                self.api.async_set_hot_water_mode.assert_not_awaited()
                self.assertIsNone(await self._saved())
                await self.hass.config_entries.async_remove(entry.entry_id)

    async def test_accepted_command_excludes_only_its_zone(self) -> None:
        """Keep an explicit Off across a reload while hot water is still restored."""
        entry = await self._setup()
        await self._start_holiday()
        # A setpoint without a mode does not replace the holiday mode of hot water.
        await self._call(
            "water_heater",
            "set_temperature",
            self._entity("water_heater", HOT_WATER_ZONE_ID),
            temperature=50.0,
        )
        await self._call(
            "climate", "set_hvac_mode", self._entity("climate", CLIMATE_ZONE_ID), hvac_mode="off"
        )
        self.api.async_set_off.assert_awaited_once_with(CLIMATE_ZONE_ID)
        self.assertEqual(
            await self._saved(),
            {"climateZones": {}, "hotWaterZones": {HOT_WATER_ZONE_ID: {"mode": "Scheduling"}}},
        )
        await self._reload(entry)
        await self._end_holiday()
        self.api.async_set_schedule.assert_not_awaited()
        self.api.async_set_hot_water_mode.assert_awaited_once_with(HOT_WATER_ZONE_ID, "schedule")

    async def test_rejected_commands_do_not_exclude_zones(self) -> None:
        """Still restore the zones when Remeha rejects a change during the holiday."""
        await self._setup()
        await self._start_holiday()
        saved = await self._saved()
        climate = self._entity("climate", CLIMATE_ZONE_ID)
        hot_water = self._entity("water_heater", HOT_WATER_ZONE_ID)
        for name in (
            "async_set_manual",
            "async_activate_heating_time_program",
            "async_set_hot_water_mode",
        ):
            getattr(self.api, name).side_effect = cloud_response_error(500)
        for domain, service, entity_id, data in (
            ("climate", "set_hvac_mode", climate, {"hvac_mode": "heat"}),
            ("climate", "set_preset_mode", climate, {"preset_mode": "clock_program_2"}),
            ("water_heater", "set_operation_mode", hot_water, {"operation_mode": "comfort"}),
        ):
            with self.subTest(service=service), self.assertRaises(ClientResponseError):
                await self._call(domain, service, entity_id, **data)
        self.assertEqual(await self._saved(), saved)

        self.api.async_set_hot_water_mode.reset_mock(side_effect=True)
        await self._end_holiday()
        self.api.async_set_schedule.assert_awaited_once_with(CLIMATE_ZONE_ID, 1)
        self.api.async_set_hot_water_mode.assert_awaited_once_with(HOT_WATER_ZONE_ID, "schedule")

    async def test_recovery_waits_for_a_command_in_progress(self) -> None:
        """Let a command decide the mode, even if its optimistic mode is rolled back."""
        for error in (None, cloud_response_error(500)):
            with self.subTest(error=error):
                self.climate["zoneMode"] = self.hot_water["dhwZoneMode"] = "Scheduling"
                self.api.async_set_schedule.reset_mock()
                entry = await self._setup()
                await self._start_holiday()
                started, release = asyncio.Event(), asyncio.Event()

                async def slow_manual(*_args) -> None:
                    started.set()
                    await release.wait()
                    if error is not None:
                        raise error

                self.api.async_set_manual.side_effect = slow_manual
                command = asyncio.create_task(
                    self._call(
                        "climate",
                        "set_hvac_mode",
                        self._entity("climate", CLIMATE_ZONE_ID),
                        hvac_mode="heat",
                    )
                )
                await started.wait()
                self._set_holiday(False)
                await self.coordinator.async_refresh()
                self.api.async_set_schedule.assert_not_awaited()
                release.set()
                result = (await asyncio.gather(command, return_exceptions=True))[0]
                self.assertIs(result, error)
                await self._settle()
                self.assertEqual(self.api.async_set_schedule.await_count, 1 if error else 0)
                await self.hass.config_entries.async_remove(entry.entry_id)

    async def test_failed_restores_stop_after_three_attempts(self) -> None:
        """Send once per check, 15 seconds apart, and warn without cloud details."""
        await self._setup()
        await self._start_holiday()
        self.api.async_set_schedule.side_effect = cloud_response_error(500)
        self.api.async_set_hot_water_mode.side_effect = TimeoutError(CLOUD_ERROR_MARKER)
        with self.assertLogs(f"custom_components.{DOMAIN}.holiday", "WARNING") as logs:
            await self._end_holiday()
            for attempt in range(1, MAX_RESTORE_ATTEMPTS + 1):
                self.assertEqual(self.api.async_set_schedule.await_count, attempt)
                self.assertEqual(self.api.async_set_hot_water_mode.await_count, attempt)
                # A regular poll between two checks must not use up an attempt.
                await self._poll()
                self.assertEqual(self.api.async_set_schedule.await_count, attempt)
                await self._tick()
        self.assertEqual(self.api.async_set_schedule.await_count, MAX_RESTORE_ATTEMPTS)
        self.assertEqual(self.timers, [])
        self.assertIsNone(await self._saved())
        output = "\n".join(logs.output)
        self.assertEqual(output.count("Could not restore all zones"), 1)
        for private in (CLOUD_ERROR_MARKER, APPLIANCE_ID, CLIMATE_ZONE_ID, HOT_WATER_ZONE_ID):
            self.assertNotIn(private, output)

    async def test_success_after_a_retry_does_not_warn(self) -> None:
        """Verify the second or last attempt before deciding whether it worked."""
        for attempts in (2, MAX_RESTORE_ATTEMPTS):
            with self.subTest(attempts=attempts):
                self.climate["zoneMode"] = self.hot_water["dhwZoneMode"] = "Scheduling"
                self.api.async_set_schedule.reset_mock()
                entry = await self._setup()
                await self._start_holiday()
                self.hot_water["dhwZoneMode"] = "Scheduling"
                with self.assertNoLogs(f"custom_components.{DOMAIN}.holiday", "WARNING"):
                    await self._end_holiday()
                    for _ in range(attempts - 1):
                        await self._tick()
                    self.climate["zoneMode"] = "Scheduling"
                    await self._tick()
                self.assertEqual(self.api.async_set_schedule.await_count, attempts)
                self.assertEqual(self.timers, [])
                self.assertIsNone(await self._saved())
                await self.hass.config_entries.async_remove(entry.entry_id)

    async def test_missing_zone_uses_up_its_attempts(self) -> None:
        """Stop looking for a zone that disappears from the dashboard."""
        await self._setup()
        await self._start_holiday()
        self.hot_water["dhwZoneMode"] = "Scheduling"
        self.appliance["climateZones"] = []
        with self.assertLogs(f"custom_components.{DOMAIN}.holiday", "WARNING"):
            await self._end_holiday()
            for _ in range(MAX_RESTORE_ATTEMPTS):
                await self._tick()
        self.assertEqual(self.timers, [])
        self.assertIsNone(await self._saved())
        self.api.async_set_schedule.assert_not_awaited()

    async def test_outage_pauses_recovery_until_the_next_good_poll(self) -> None:
        """Neither retry nor give up while the cloud cannot report the zone modes."""
        await self._setup()
        await self._start_holiday()
        await self._end_holiday()
        healthy = self.api.async_get_dashboard.side_effect
        self.api.async_get_dashboard.side_effect = cloud_response_error(503)
        await self._tick()
        for _ in range(5):
            await self._poll()
        self.assertEqual(self.timers, [])
        self.api.async_set_schedule.assert_awaited_once()
        self.assertIsNotNone(await self._saved())

        self.api.async_get_dashboard.side_effect = healthy
        await self._poll()
        self.assertEqual(self.api.async_set_schedule.await_count, 2)
        self.assertEqual(len(self.timers), 1)

    async def test_unauthorized_restore_waits_for_reauthentication(self) -> None:
        """Keep the saved modes and stop sending until the entry is loaded again."""
        entry = await self._setup()
        await self._start_holiday()
        self.api.async_set_schedule.side_effect = cloud_response_error(401)
        with patch.object(entry, "async_start_reauth") as start_reauth:
            await self._end_holiday()
            await self._poll()
        start_reauth.assert_called_once_with(self.hass)
        self.api.async_set_schedule.assert_awaited_once()
        self.api.async_set_hot_water_mode.assert_not_awaited()
        self.assertEqual(self.timers, [])

        self.api.async_set_schedule.side_effect = None
        await self._reload(entry)
        self.assertEqual(self.api.async_set_schedule.await_count, 2)
        self.api.async_set_hot_water_mode.assert_awaited_once()

    async def test_unload_cancels_a_restore_in_progress(self) -> None:
        """Stop the old check on reload and continue from the saved modes."""
        entry = await self._setup()
        await self._start_holiday()
        cancelled = []

        async def hanging_schedule(*_args) -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.append(True)
                raise

        self.api.async_set_schedule.side_effect = hanging_schedule
        self._set_holiday(False)
        await self.coordinator.async_refresh()
        self.api.async_set_schedule.assert_awaited_once()
        self.assertTrue(await self.hass.config_entries.async_unload(entry.entry_id))
        self.assertEqual(cancelled, [True])
        self.assertEqual(self.timers, [])
        self.api.async_set_hot_water_mode.assert_not_awaited()

        self.api.async_set_schedule.side_effect = None
        await self.hass.config_entries.async_setup(entry.entry_id)
        await self._loaded(entry)
        self.assertEqual(self.api.async_set_schedule.await_count, 2)
        self.api.async_set_hot_water_mode.assert_awaited_once()

        # Unloading also cancels the pending check.
        self.assertEqual(len(self.timers), 1)
        self.assertTrue(await self.hass.config_entries.async_unload(entry.entry_id))
        self.assertEqual(self.timers, [])

    async def test_new_holiday_during_recovery_keeps_saved_modes(self) -> None:
        """Merge zones that recovered with zones that still show the holiday mode."""
        await self._setup()
        await self._start_holiday()
        self.hot_water["dhwZoneMode"] = "ContinuousComfort"
        await self._end_holiday()
        self.assertEqual(len(self.timers), 1)

        await self._start_holiday()
        self.assertEqual(self.timers, [])
        self.assertEqual(
            await self._saved(),
            {
                "climateZones": {CLIMATE_ZONE_ID: {"mode": "Scheduling", "program": 1}},
                "hotWaterZones": {HOT_WATER_ZONE_ID: {"mode": "ContinuousComfort"}},
            },
        )
        await self._end_holiday()
        self.api.async_set_hot_water_mode.assert_awaited_once_with(
            HOT_WATER_ZONE_ID, "continuous-comfort"
        )

    async def test_another_holiday_replaces_a_restore_in_progress(self) -> None:
        """Abandon the old check when a holiday starts and ends during its request."""
        await self._setup()
        await self._start_holiday()
        release = asyncio.Event()

        async def slow_schedule(*_args) -> None:
            await release.wait()

        self.api.async_set_schedule.side_effect = slow_schedule
        for active in (False, True, False):
            self._set_holiday(active)
            await self.coordinator.async_refresh()
        self.api.async_set_schedule.assert_awaited_once()
        release.set()
        await self._settle()
        self.assertEqual(self.api.async_set_schedule.await_count, 2)
        self.api.async_set_hot_water_mode.assert_awaited_once()
        self.assertEqual(len(self.timers), 1)

    async def test_unusable_storage_does_not_block_setup(self) -> None:
        """Skip malformed zones, keep valid ones, and survive a failed read."""
        self.climate["zoneMode"] = "FrostProtection"
        self.hot_water["dhwZoneMode"] = "Off"
        unusable = (
            [],
            {"appliances": []},
            {"appliances": {APPLIANCE_ID: None}},
            {"appliances": {APPLIANCE_ID: {"climateZones": []}}},
            OSError(CLOUD_ERROR_MARKER),
        )
        partly_usable = tuple(
            {
                "appliances": {
                    APPLIANCE_ID: {
                        "climateZones": {CLIMATE_ZONE_ID: target},
                        "hotWaterZones": {HOT_WATER_ZONE_ID: {"mode": "Scheduling"}},
                    }
                }
            }
            for target in (
                "Manual",
                {"mode": []},
                {"mode": "Unknown"},
                {"mode": "Manual", "setpoint": None},
                {"mode": "Manual", "setpoint": True},
                {"mode": "Manual", "setpoint": float("nan")},
                {"mode": "Scheduling", "program": "1"},
            )
        )
        real_load = Store.async_load
        for stored, restored in (
            *((document, 0) for document in unusable),
            *((document, 1) for document in partly_usable),
        ):

            async def load(store, stored=stored):
                if "holiday_modes" not in store.key:
                    return await real_load(store)
                if isinstance(stored, Exception):
                    raise stored
                return stored

            with self.subTest(stored=stored), patch.object(Store, "async_load", load):
                self.api.async_set_hot_water_mode.reset_mock()
                entry = await self._setup()
                self.api.async_set_manual.assert_not_awaited()
                self.api.async_set_schedule.assert_not_awaited()
                self.assertEqual(self.api.async_set_hot_water_mode.await_count, restored)
                await self.hass.config_entries.async_remove(entry.entry_id)
