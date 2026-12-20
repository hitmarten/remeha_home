"""Verify holiday mode monitoring, actions, persistence, and zone restoration."""

from copy import deepcopy
from datetime import date, datetime
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_ENTITY_ID, STATE_OFF, STATE_ON
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from custom_components.remeha_home_hitmarten.const import DOMAIN
from custom_components.remeha_home_hitmarten.holiday import (
    MAX_RESTORE_ATTEMPTS,
    RETRY_DELAY,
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


class HolidayModeTest(HomeAssistantTestCase):
    """Exercise holiday sensor, scheduling/cancel actions, restart, and retries."""

    async def asyncSetUp(self) -> None:
        """Start with a holiday-capable appliance and controllable timers."""
        await super().asyncSetUp()
        self.now = datetime(2026, 7, 1, 12, 0, tzinfo=ZoneInfo("Europe/Amsterdam"))
        self.enterContext(
            patch(
                f"custom_components.{DOMAIN}.binary_sensor.dt_util.now",
                side_effect=lambda: self.now,
            )
        )
        self.dashboard = load_fixture("dashboard.json")
        appliance = self.dashboard["appliances"][0]
        appliance["holidaySchedule"] = {
            "startTime": UNSET_START,
            "endTime": UNSET_START,
            "active": False,
        }
        appliance["hotWaterZones"][0].update(load_fixture("hot_water_zones.json")["tank"])
        self.api.async_get_dashboard.side_effect = lambda: deepcopy(self.dashboard)
        self.registry = entity_registry.async_get(self.hass)

    async def _setup(self, entry=None):
        entry = entry or make_config_entry("Test Home", minor_version=2)
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        return entry

    def _holiday_entity(self) -> str | None:
        return self.registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_holiday_mode"
        )

    def _set_holiday(self, active: bool, start: str = UNSET_START, end: str = UNSET_START) -> None:
        self.dashboard["appliances"][0]["holidaySchedule"] = {
            "startTime": start,
            "endTime": end,
            "active": active,
        }

    def _start_holiday_modes(self) -> None:
        appliance = self.dashboard["appliances"][0]
        appliance["climateZones"][0]["zoneMode"] = "FrostProtection"
        appliance["hotWaterZones"][0]["dhwZoneMode"] = "Off"
        self._set_holiday(True, "2026-07-02T00:00:01Z", "2026-07-10T00:00:01Z")

    def _end_holiday(self) -> None:
        self._set_holiday(False, UNSET_START, UNSET_START)

    async def test_sensor_dates_schedule_cancel_and_validation(self) -> None:
        """Expose dates, validate bounds, update dates immediately, and redact errors."""
        entry = await self._setup()
        holiday = self._holiday_entity()
        state = self.hass.states.get(holiday)
        self.assertEqual(state.state, STATE_OFF)
        self.assertIsNone(state.attributes["start_date"])
        self.assertIsNone(state.attributes["end_date"])

        # Reject invalid ranges and end dates not in the future.
        for start, end, expected_key in (
            ("2026-07-10", "2026-07-10", "holiday_invalid_range"),
            ("2026-07-10", "2026-07-05", "holiday_invalid_range"),
            ("2026-06-20", "2026-07-01", "holiday_end_in_past"),
        ):
            with self.subTest(start=start, end=end), self.assertRaises(ServiceValidationError) as err:
                await self.hass.services.async_call(
                    DOMAIN,
                    "set_holiday_mode",
                    {ATTR_ENTITY_ID: holiday, "start_date": start, "end_date": end},
                    blocking=True,
                )
            self.assertEqual(err.exception.translation_key, expected_key)
        self.api.async_set_holiday_schedule.assert_not_awaited()

        # Valid schedule updates dates immediately even while dashboard stays stale.
        await self.hass.services.async_call(
            DOMAIN,
            "set_holiday_mode",
            {
                ATTR_ENTITY_ID: holiday,
                "start_date": "2026-07-05",
                "end_date": "2026-07-12",
            },
            blocking=True,
        )
        self.api.async_set_holiday_schedule.assert_awaited_once_with(
            APPLIANCE_ID, date(2026, 7, 5), date(2026, 7, 12)
        )
        state = self.hass.states.get(holiday)
        self.assertEqual(state.state, STATE_OFF)
        self.assertEqual(state.attributes["start_date"], "2026-07-05")
        self.assertEqual(state.attributes["end_date"], "2026-07-12")

        # Cancel clears dates immediately even while dashboard still reports scheduled dates.
        self._set_holiday(True, "2026-07-05T00:00:01Z", "2026-07-12T00:00:01Z")
        await self.hass.services.async_call(
            DOMAIN,
            "cancel_holiday_mode",
            {ATTR_ENTITY_ID: holiday},
            blocking=True,
        )
        self.api.async_cancel_holiday_schedule.assert_awaited_once_with(APPLIANCE_ID)
        state = self.hass.states.get(holiday)
        self.assertIsNone(state.attributes["start_date"])
        self.assertIsNone(state.attributes["end_date"])

        # Errors are redacted and 401 triggers reauth.
        self.api.async_set_holiday_schedule.side_effect = cloud_response_error(401)
        with (
            patch.object(entry, "async_start_reauth") as start_reauth,
            self.assertLogs(f"custom_components.{DOMAIN}.binary_sensor", "WARNING") as logs,
            self.assertRaises(HomeAssistantError),
        ):
            await self.hass.services.async_call(
                DOMAIN,
                "set_holiday_mode",
                {
                    ATTR_ENTITY_ID: holiday,
                    "start_date": "2026-07-05",
                    "end_date": "2026-07-12",
                },
                blocking=True,
            )
        start_reauth.assert_called_once_with(self.hass)
        self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))
        self.assertNotIn(APPLIANCE_ID, "\n".join(logs.output))

    async def test_natural_expiration_and_restart_during_holiday(self) -> None:
        """Persist pre-holiday modes across reload and restore once when holiday ends."""
        entry = await self._setup()
        holiday = self._holiday_entity()
        self._start_holiday_modes()
        await self.coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(holiday).state, STATE_ON)

        store = Store(self.hass, 1, storage_key(entry), atomic_writes=True)
        saved = await store.async_load()
        self.assertEqual(
            saved["appliances"][APPLIANCE_ID],
            {
                "climateZones": {CLIMATE_ZONE_ID: {"mode": "Scheduling", "program": 1}},
                "hotWaterZones": {HOT_WATER_ZONE_ID: {"mode": "Scheduling"}},
            },
        )

        # Simulate Home Assistant restart / reload while holiday is active.
        await self.hass.config_entries.async_reload(entry.entry_id)
        await self.hass.async_block_till_done()
        self.coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]

        # Holiday ends naturally, appliance already shows Scheduling for climate (stuck setpoint)
        # and Off for DHW: both still restore once.
        self._end_holiday()
        self.dashboard["appliances"][0]["climateZones"][0]["zoneMode"] = "Scheduling"
        self.dashboard["appliances"][0]["hotWaterZones"][0]["dhwZoneMode"] = "Off"
        await self.coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.api.async_set_schedule.assert_awaited_once_with(CLIMATE_ZONE_ID, 1)
        self.api.async_set_hot_water_mode.assert_awaited_once_with(HOT_WATER_ZONE_ID, "schedule")

        # Entry removal cleans up persisted holiday storage.
        await self.hass.config_entries.async_remove(entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertIsNone(await store.async_load())

    async def test_manual_and_app_changes_respected_across_reload(self) -> None:
        """Explicit HA commands exclude only that zone; app changes are not overwritten."""
        entry = await self._setup()
        self.dashboard["appliances"][0]["climateZones"][0]["zoneMode"] = "Manual"
        self.dashboard["appliances"][0]["climateZones"][0]["setPoint"] = 20.5
        self.dashboard["appliances"][0]["hotWaterZones"][0]["dhwZoneMode"] = "ContinuousComfort"
        await self.coordinator.async_refresh()
        await self.hass.async_block_till_done()

        self._start_holiday_modes()
        await self.coordinator.async_refresh()
        await self.hass.async_block_till_done()

        climate_id = self.registry.async_get_entity_id(
            "climate", DOMAIN, f"{DOMAIN}_{CLIMATE_ZONE_ID}"
        )
        # Validation failure must NOT exclude the zone.
        with self.assertRaises(ServiceValidationError):
            await self.hass.services.async_call(
                "water_heater",
                "set_temperature",
                {
                    ATTR_ENTITY_ID: self.registry.async_get_entity_id(
                        "water_heater", DOMAIN, f"{DOMAIN}_{HOT_WATER_ZONE_ID}"
                    ),
                    "temperature": 99.0,
                },
                blocking=True,
            )

        # Explicit climate off excludes only climate; hot water still restores across reload.
        await self.hass.services.async_call(
            "climate",
            "set_hvac_mode",
            {ATTR_ENTITY_ID: climate_id, "hvac_mode": "off"},
            blocking=True,
        )
        self.api.async_set_off.assert_awaited_once_with(CLIMATE_ZONE_ID)
        await self.hass.config_entries.async_reload(entry.entry_id)
        await self.hass.async_block_till_done()
        self.coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]

        self._end_holiday()
        await self.coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.api.async_set_manual.assert_not_awaited()
        self.api.async_set_hot_water_mode.assert_awaited_once_with(
            HOT_WATER_ZONE_ID, "continuous-comfort"
        )

    async def test_app_override_during_holiday_is_not_overwritten(self) -> None:
        """A zone already in Manual after the holiday ends keeps the app's choice."""
        await self._setup()
        self._start_holiday_modes()
        await self.coordinator.async_refresh()
        await self.hass.async_block_till_done()

        self._end_holiday()
        self.dashboard["appliances"][0]["climateZones"][0]["zoneMode"] = "Manual"
        self.dashboard["appliances"][0]["hotWaterZones"][0]["dhwZoneMode"] = "Scheduling"
        await self.coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.api.async_set_schedule.assert_not_awaited()
        self.api.async_set_hot_water_mode.assert_not_awaited()

    async def test_bounded_retries_and_redacted_warning(self) -> None:
        """Retry failed restores up to 3 times at 15s intervals, then stop cleanly."""
        callbacks = []

        def fake_call_later(hass, delay, action):
            self.assertEqual(delay, RETRY_DELAY.total_seconds())
            callbacks.append(action)
            return lambda: None

        with patch(
            f"custom_components.{DOMAIN}.holiday.async_call_later",
            side_effect=fake_call_later,
        ):
            entry = await self._setup()
            self._start_holiday_modes()
            await self.coordinator.async_refresh()
            await self.hass.async_block_till_done()

            self.api.async_set_schedule.side_effect = cloud_response_error(500)
            self.api.async_set_hot_water_mode.side_effect = cloud_response_error(500)
            self._end_holiday()

            with self.assertLogs(f"custom_components.{DOMAIN}.holiday", "WARNING") as logs:
                await self.coordinator.async_refresh()
                await self.hass.async_block_till_done()
                # Fire retries until bounded attempts are exhausted.
                while callbacks:
                    action = callbacks.pop(0)
                    action(dt_util.utcnow())
                    await self.hass.async_block_till_done()

            self.assertEqual(self.api.async_set_schedule.await_count, MAX_RESTORE_ATTEMPTS)
            self.assertEqual(self.api.async_set_hot_water_mode.await_count, MAX_RESTORE_ATTEMPTS)
            output = "\n".join(logs.output)
            self.assertIn("Could not restore all zones after holiday mode ended", output)
            self.assertNotIn(CLOUD_ERROR_MARKER, output)
            self.assertNotIn(APPLIANCE_ID, output)
            self.assertNotIn(CLIMATE_ZONE_ID, output)
            self.assertIsNone(
                (await Store(self.hass, 1, storage_key(entry), atomic_writes=True).async_load())[
                    "appliances"
                ].get(APPLIANCE_ID)
            )
