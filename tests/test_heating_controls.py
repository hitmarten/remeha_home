"""Verify heating-curve, activity temperature, and preheat controls."""

import asyncio
from copy import deepcopy
from unittest.mock import patch

from aiohttp import ClientResponseError
from homeassistant.components.number import (
    ATTR_VALUE,
    DOMAIN as NUMBER_DOMAIN,
    SERVICE_SET_VALUE,
)
from homeassistant.components.switch import DOMAIN as SWITCH_DOMAIN
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    STATE_OFF,
    STATE_ON,
    STATE_UNAVAILABLE,
)
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import entity_registry

from custom_components.remeha_home_hitmarten.const import DOMAIN
from custom_components.remeha_home_hitmarten.coordinator import (
    PREHEAT_SETTLE_SECONDS,
    SCHEDULE_INTERVAL_SECONDS,
)
from remeha_fixtures import (
    CLOUD_ERROR_MARKER,
    HomeAssistantTestCase,
    cloud_response_error,
    load_fixture,
    make_config_entry,
)

APPLIANCE_ID = "test-appliance"
ZONE_ID = "test-climate-zone"
OTHER_ZONE_ID = "second-climate-zone"


class HeatingControlsTestCase(HomeAssistantTestCase):
    """Set up a mock clock and helper lookups for configuration entities."""

    async def asyncSetUp(self) -> None:
        """Start with a controllable monotonic clock and valid heating curve."""
        await super().asyncSetUp()
        self.clock = self.enterContext(
            patch(f"custom_components.{DOMAIN}.coordinator.monotonic", return_value=0.0)
        )
        self.dashboard = load_fixture("dashboard.json")
        self.api.async_get_dashboard.side_effect = lambda: deepcopy(self.dashboard)
        self.curve = load_fixture("heating_curve.json")
        self.api.async_get_heating_curve.side_effect = None
        self.api.async_get_heating_curve.return_value = deepcopy(self.curve)

    async def _setup(self):
        entry = make_config_entry("Test Home", minor_version=2)
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        self.registry = entity_registry.async_get(self.hass)
        return entry

    def _entity_id(self, platform: str, key: str, zone_id: str = ZONE_ID) -> str | None:
        return self.registry.async_get_entity_id(
            platform, DOMAIN, f"{DOMAIN}_{zone_id}_{key}"
        )

    def _number_entity(self, entity_id: str):
        return self.hass.data["entity_components"]["number"].get_entity(entity_id)

    async def _set_number(self, entity_id: str, value: float) -> None:
        await self.hass.services.async_call(
            NUMBER_DOMAIN,
            SERVICE_SET_VALUE,
            {ATTR_ENTITY_ID: entity_id, ATTR_VALUE: value},
            blocking=True,
        )

    async def _set_switch(self, entity_id: str, service: str) -> None:
        await self.hass.services.async_call(
            SWITCH_DOMAIN,
            service,
            {ATTR_ENTITY_ID: entity_id},
            blocking=True,
        )


class HeatingCurveTest(HeatingControlsTestCase):
    """Test gating, limit checks, serialization, and stale reads for heating curves."""

    async def test_gating_on_limits_and_values(self) -> None:
        """Missing limits or values omit controls; vanishing limits disable them."""
        for bad_field, bad_value, omitted_key, kept_key in (
            ("maximumSlope", None, "heating_curve_slope", "heating_curve_base_setpoint"),
            ("minimumSlope", True, "heating_curve_slope", "heating_curve_base_setpoint"),
            ("incrementSlope", 0, "heating_curve_slope", "heating_curve_base_setpoint"),
            ("maximumBaseSetpoint", 5.0, "heating_curve_base_setpoint", "heating_curve_slope"),
        ):
            with self.subTest(bad_field=bad_field):
                broken = deepcopy(self.curve)
                broken[bad_field] = bad_value
                self.api.async_get_heating_curve.return_value = broken
                entry = await self._setup()
                self.assertIsNone(self._entity_id("number", omitted_key))
                self.assertIsNotNone(self._entity_id("number", kept_key))
                await self.hass.config_entries.async_remove(entry.entry_id)
                await self.hass.async_block_till_done()

        # Missing either value omits both numbers because writes always send the pair.
        missing_base = deepcopy(self.curve)
        del missing_base["baseSetpoint"]
        self.api.async_get_heating_curve.return_value = missing_base
        entry = await self._setup()
        self.assertIsNone(self._entity_id("number", "heating_curve_slope"))
        self.assertIsNone(self._entity_id("number", "heating_curve_base_setpoint"))
        await self.hass.config_entries.async_remove(entry.entry_id)
        await self.hass.async_block_till_done()

        # Valid curve loads both entities; dropping a limit later makes it unavailable.
        self.api.async_get_heating_curve.return_value = deepcopy(self.curve)
        await self._setup()
        slope_id = self._entity_id("number", "heating_curve_slope")
        base_id = self._entity_id("number", "heating_curve_base_setpoint")
        slope_entity = self._number_entity(slope_id)
        self.assertEqual(self.hass.states.get(slope_id).state, "1.2")
        self.assertEqual(self.hass.states.get(base_id).state, "20.0")

        # Out-of-range, NaN, inf, bool, and off-step writes are rejected without calling API.
        for bad_val, expected_key in (
            (5.0, "heating_curve_out_of_range"),
            (float("nan"), "heating_curve_out_of_range"),
            (float("inf"), "heating_curve_out_of_range"),
            (True, "heating_curve_out_of_range"),
            (1.25, "value_not_multiple_of_step"),
        ):
            with self.subTest(bad_val=bad_val), self.assertRaises(ServiceValidationError) as err:
                await slope_entity.async_set_native_value(bad_val)
            self.assertEqual(err.exception.translation_key, expected_key)
        self.api.async_set_heating_curve.assert_not_awaited()

        # Fine steps (< 0.01) keep full precision without rounding to 2 decimals.
        fine = deepcopy(self.curve)
        fine.update(slope=0.125, minimumSlope=0.125, incrementSlope=0.005)
        self.api.async_get_heating_curve.return_value = fine
        self.clock.return_value += SCHEDULE_INTERVAL_SECONDS
        await self.coordinator.async_refresh()
        await slope_entity.async_set_native_value(0.135)
        self.api.async_set_heating_curve.assert_awaited_once_with(ZONE_ID, 0.135, 20.0)

        # Next poll drops maximumSlope -> slope goes unavailable and direct write fails safely.
        broken = deepcopy(self.curve)
        del broken["maximumSlope"]
        self.api.async_get_heating_curve.return_value = broken
        self.clock.return_value += SCHEDULE_INTERVAL_SECONDS
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(slope_id).state, STATE_UNAVAILABLE)
        self.assertEqual(self.hass.states.get(base_id).state, "20.0")
        with self.assertRaises(HomeAssistantError) as unavailable:
            await slope_entity.async_set_native_value(1.5)
        self.assertEqual(unavailable.exception.translation_key, "heating_curve_unavailable")

    async def test_consecutive_writes_stale_reads_and_rejection(self) -> None:
        """Retain confirmed writes across stale polls, same-tick reads, 401, and rejections."""
        await self._setup()
        slope_id = self._entity_id("number", "heating_curve_slope")
        base_id = self._entity_id("number", "heating_curve_base_setpoint")
        self.api.async_get_heating_curve.return_value = deepcopy(self.curve)

        await self._set_number(slope_id, 1.5)
        # Stale poll right between consecutive writes must keep slope 1.5.
        await self.coordinator.async_refresh()
        await self._set_number(base_id, 22.0)
        self.assertEqual(
            self.api.async_set_heating_curve.await_args_list[0].args,
            (ZONE_ID, 1.5, 20.0),
        )
        self.assertEqual(
            self.api.async_set_heating_curve.await_args_list[1].args,
            (ZONE_ID, 1.5, 22.0),
        )
        self.assertEqual(self.hass.states.get(slope_id).state, "1.5")
        self.assertEqual(self.hass.states.get(base_id).state, "22.0")

        # Rejected write leaves confirmed values intact.
        self.api.async_set_heating_curve.side_effect = cloud_response_error(500)
        with self.assertRaises(ClientResponseError):
            await self._set_number(slope_id, 2.5)
        self.assertEqual(self.hass.states.get(slope_id).state, "1.5")
        self.api.async_set_heating_curve.side_effect = None
        await self._set_number(base_id, 23.0)
        self.assertEqual(
            self.api.async_set_heating_curve.await_args_list[-1].args,
            (ZONE_ID, 1.5, 23.0),
        )

        # Same-tick in-flight GET started before a write completes must be discarded.
        async def stale_get_same_tick(zone_id: str) -> dict:
            await self._set_number(slope_id, 1.8)
            return deepcopy(self.curve)

        self.clock.return_value += SCHEDULE_INTERVAL_SECONDS
        self.api.async_get_heating_curve.side_effect = stale_get_same_tick
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(slope_id).state, "1.8")
        self.assertEqual(self.hass.states.get(base_id).state, "23.0")

        # Post-401 reauth poll inside the settle window keeps confirmed values.
        self.clock.return_value += 60.0
        self.coordinator._heating_curves[ZONE_ID].last_attempt = None
        self.api.async_get_heating_curve.side_effect = cloud_response_error(401)
        with self.assertLogs(f"custom_components.{DOMAIN}.coordinator", "ERROR"):
            await self.coordinator.async_refresh()
        self.api.async_get_heating_curve.side_effect = None
        self.api.async_get_heating_curve.return_value = deepcopy(self.curve)
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(slope_id).state, "1.8")
        self.assertEqual(self.hass.states.get(base_id).state, "23.0")

    async def test_concurrent_writes_are_serialized(self) -> None:
        """Overlapping slope and base writes must not clobber each other."""
        await self._setup()
        slope_id = self._entity_id("number", "heating_curve_slope")
        base_id = self._entity_id("number", "heating_curve_base_setpoint")
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def slow_write(zone_id: str, slope: float, base: float) -> None:
            calls.append((slope, base))
            if len(calls) == 1:
                entered.set()
                await release.wait()

        self.api.async_set_heating_curve.side_effect = slow_write
        first = asyncio.create_task(self._set_number(slope_id, 1.6))
        await entered.wait()
        second = asyncio.create_task(self._set_number(base_id, 21.5))
        await asyncio.sleep(0)
        self.assertEqual(len(calls), 1)
        release.set()
        await asyncio.gather(first, second)
        self.assertEqual(calls, [(1.6, 20.0), (1.6, 21.5)])

    async def test_unsupported_statuses_vs_retryable_and_401(self) -> None:
        """404/405/501 stop polling quietly; 400/403/429/503/non-dict retry; 401 reauths."""
        for status in (404, 405, 501):
            with self.subTest(unsupported_status=status):
                self.api.async_get_heating_curve.reset_mock()
                self.api.async_get_heating_curve.side_effect = cloud_response_error(status)
                with self.assertLogs(f"custom_components.{DOMAIN}.coordinator", "DEBUG") as logs:
                    entry = await self._setup()
                self.assertEqual(self.api.async_get_heating_curve.await_count, 1)
                self.assertNotIn(ZONE_ID, "\n".join(logs.output))
                self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))
                self.clock.return_value += SCHEDULE_INTERVAL_SECONDS
                await self.coordinator.async_refresh()
                self.assertEqual(self.api.async_get_heating_curve.await_count, 1)
                await self.hass.config_entries.async_remove(entry.entry_id)
                await self.hass.async_block_till_done()

        self.api.async_get_heating_curve.side_effect = cloud_response_error(400)
        with self.assertLogs(f"custom_components.{DOMAIN}.coordinator", "WARNING"):
            await self._setup()
        for status in (403, 429, 503):
            self.api.async_get_heating_curve.side_effect = cloud_response_error(status)
            self.clock.return_value += SCHEDULE_INTERVAL_SECONDS
            with self.assertLogs(f"custom_components.{DOMAIN}.coordinator", "WARNING"):
                await self.coordinator.async_refresh()
            self.assertTrue(self.coordinator.last_update_success)

        # Non-dict response logs warning and leaves zone retryable.
        self.api.async_get_heating_curve.side_effect = None
        self.api.async_get_heating_curve.return_value = ["unexpected"]
        self.clock.return_value += SCHEDULE_INTERVAL_SECONDS
        with self.assertLogs(f"custom_components.{DOMAIN}.coordinator", "WARNING"):
            await self.coordinator.async_refresh()

        self.api.async_get_heating_curve.return_value = deepcopy(self.curve)
        self.clock.return_value += SCHEDULE_INTERVAL_SECONDS
        await self.coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.assertIsNotNone(self._entity_id("number", "heating_curve_slope"))

        # HTTP 401 propagates as ConfigEntryAuthFailed.
        self.api.async_get_heating_curve.side_effect = cloud_response_error(401)
        self.clock.return_value += SCHEDULE_INTERVAL_SECONDS
        with self.assertLogs(f"custom_components.{DOMAIN}.coordinator", "ERROR"):
            await self.coordinator.async_refresh()
        self.assertFalse(self.coordinator.last_update_success)
        self.assertIsInstance(self.coordinator.last_exception, ConfigEntryAuthFailed)


class ActivityTemperaturesTest(HeatingControlsTestCase):
    """Test heating activity temperature numbers and cooling preservation."""

    async def test_consecutive_writes_keep_first_and_preserve_cooling(self) -> None:
        """Retain written heating temperatures across stale reads and empty mid-write GET."""
        await self._setup()
        home_id = self._entity_id("number", "activity_1_temperature")
        sleep_id = self._entity_id("number", "activity_2_temperature")
        self.assertEqual(self.hass.states.get(home_id).state, "20.0")
        self.assertEqual(self.hass.states.get(sleep_id).state, "17.0")
        self.api.async_get_activities.return_value = load_fixture("schedules.json")["activities"]

        await self._set_number(home_id, 21.5)
        await self.coordinator.async_refresh()
        await self._set_number(sleep_id, 18.0)

        first, second = (
            call.args[1] for call in self.api.async_set_heating_activities.await_args_list
        )
        self.assertEqual(
            first,
            [
                {"activityNumber": 1, "temperature": 21.5},
                {"activityNumber": 2, "temperature": 17.0},
            ],
        )
        self.assertEqual(
            second,
            [
                {"activityNumber": 1, "temperature": 21.5},
                {"activityNumber": 2, "temperature": 18.0},
            ],
        )
        cooling = [
            item
            for item in self.coordinator.get_activities(ZONE_ID)
            if item.get("type") == "Cooling"
        ]
        self.assertEqual(
            cooling,
            [{"activityNumber": 1, "type": "Cooling", "name": "Home", "temperature": 26.0}],
        )

        # Rejected write leaves confirmed temperatures intact for subsequent writes.
        self.api.async_set_heating_activities.side_effect = cloud_response_error(500)
        with self.assertRaises(ClientResponseError):
            await self._set_number(home_id, 24.0)
        self.assertEqual(self.hass.states.get(home_id).state, "21.5")
        self.api.async_set_heating_activities.side_effect = None
        await self._set_number(sleep_id, 18.5)
        self.assertEqual(
            self.api.async_set_heating_activities.await_args_list[-1].args[1],
            [
                {"activityNumber": 1, "temperature": 21.5},
                {"activityNumber": 2, "temperature": 18.5},
            ],
        )

        # Same-tick in-flight GET returning [] while a PUT runs must not wipe the write.
        async def empty_activities_while_writing(zone_id: str) -> list[dict]:
            await self._set_number(home_id, 22.0)
            return []

        self.clock.return_value += SCHEDULE_INTERVAL_SECONDS
        self.api.async_get_activities.side_effect = empty_activities_while_writing
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(home_id).state, "22.0")
        self.assertEqual(self.hass.states.get(sleep_id).state, "18.5")

    async def test_concurrent_activity_writes_are_serialized(self) -> None:
        """Overlapping activity writes serialize on activity_locks per zone."""
        await self._setup()
        home_id = self._entity_id("number", "activity_1_temperature")
        sleep_id = self._entity_id("number", "activity_2_temperature")
        entered = asyncio.Event()
        release = asyncio.Event()
        payloads = []

        async def slow_put(zone_id: str, activities: list[dict]) -> None:
            payloads.append(deepcopy(activities))
            if len(payloads) == 1:
                entered.set()
                await release.wait()

        self.api.async_set_heating_activities.side_effect = slow_put
        first = asyncio.create_task(self._set_number(home_id, 21.0))
        await entered.wait()
        second = asyncio.create_task(self._set_number(sleep_id, 18.0))
        await asyncio.sleep(0)
        self.assertEqual(len(payloads), 1)
        release.set()
        await asyncio.gather(first, second)
        self.assertEqual(
            payloads,
            [
                [
                    {"activityNumber": 1, "temperature": 21.0},
                    {"activityNumber": 2, "temperature": 17.0},
                ],
                [
                    {"activityNumber": 1, "temperature": 21.0},
                    {"activityNumber": 2, "temperature": 18.0},
                ],
            ],
        )

    def _activities_with_limits(self) -> list[dict]:
        """Return synthetic activities where only Home reports its own limits."""
        return [
            {
                "activityNumber": 1,
                "type": "Cooling",
                "name": "Home",
                "temperature": 26.0,
                "setPointMin": 20.0,
                "setPointMax": 30.0,
                "increment": 0.5,
            },
            {
                "activityNumber": 1,
                "type": "Heating",
                "name": "Home",
                "temperature": 20.0,
                "setPointMin": 12.0,
                "setPointMax": 24.0,
                "increment": 0.1,
            },
            {"activityNumber": 2, "type": "Heating", "name": "Sleep", "temperature": 17.0},
        ]

    def _limit_attributes(self, entity_id: str) -> tuple[float, float, float]:
        attributes = self.hass.states.get(entity_id).attributes
        return attributes["min"], attributes["max"], attributes["step"]

    async def test_per_activity_limits_and_step(self) -> None:
        """Use each activity's own limits and step, falling back to the zone's limits."""
        self.api.async_get_activities.return_value = self._activities_with_limits()
        await self._setup()
        home_id = self._entity_id("number", "activity_1_temperature")
        sleep_id = self._entity_id("number", "activity_2_temperature")
        self.assertEqual(self._limit_attributes(home_id), (12.0, 24.0, 0.1))
        self.assertEqual(self._limit_attributes(sleep_id), (5.0, 30.0, 0.5))

        # Inside the zone's limits but outside the activity's own.
        with self.assertRaises(ServiceValidationError) as err:
            await self._number_entity(home_id).async_set_native_value(25.0)
        self.assertEqual(err.exception.translation_key, "activity_temperature_out_of_range")

        # The activity's finer step is accepted; the fallback step still applies elsewhere.
        await self._set_number(home_id, 20.3)
        self.assertEqual(
            self.api.async_set_heating_activities.await_args.args[1],
            [
                {"activityNumber": 1, "temperature": 20.3},
                {"activityNumber": 2, "temperature": 17.0},
            ],
        )
        with self.assertRaises(ServiceValidationError) as err:
            await self._number_entity(sleep_id).async_set_native_value(17.3)
        self.assertEqual(err.exception.translation_key, "value_not_multiple_of_step")
        self.assertEqual(self.api.async_set_heating_activities.await_count, 1)

        # A confirmed write keeps the activity's limits.
        self.assertEqual(self.hass.states.get(home_id).state, "20.3")
        self.assertEqual(self._limit_attributes(home_id), (12.0, 24.0, 0.1))

    async def test_activity_limits_without_zone_limits(self) -> None:
        """An activity with its own limits needs no zone limits; one without is omitted."""
        zone = self.dashboard["appliances"][0]["climateZones"][0]
        del zone["setPointMin"], zone["setPointMax"]
        self.api.async_get_activities.return_value = self._activities_with_limits()
        await self._setup()
        home_id = self._entity_id("number", "activity_1_temperature")
        self.assertIsNotNone(home_id)
        self.assertEqual(self._limit_attributes(home_id), (12.0, 24.0, 0.1))
        self.assertIsNone(self._entity_id("number", "activity_2_temperature"))

    async def test_gating_on_limits_and_complete_activities(self) -> None:
        """Omit invalid/incomplete/cooling-only entries; reject NaN and off-step writes."""
        # Incomplete temperatures on setup omit activity numbers entirely.
        incomplete = load_fixture("schedules.json")["activities"]
        incomplete[2]["temperature"] = None
        self.api.async_get_activities.return_value = incomplete
        entry = await self._setup()
        self.assertIsNone(self._entity_id("number", "activity_1_temperature"))
        self.assertIsNone(self._entity_id("number", "activity_2_temperature"))
        await self.hass.config_entries.async_remove(entry.entry_id)
        await self.hass.async_block_till_done()

        # Duplicate activityNumber and cooling-only activity are omitted.
        self.api.async_get_activities.return_value = [
            {"activityNumber": 1, "type": "Heating", "name": "Home", "temperature": 20.0},
            {"activityNumber": 1, "type": "Heating", "name": "Dup", "temperature": 19.0},
            {"activityNumber": 9, "type": "Cooling", "name": "Cool", "temperature": 25.0},
        ]
        entry = await self._setup()
        self.assertIsNone(self._entity_id("number", "activity_1_temperature"))
        self.assertIsNone(self._entity_id("number", "activity_9_temperature"))
        await self.hass.config_entries.async_remove(entry.entry_id)
        await self.hass.async_block_till_done()

        # Missing zone limits omit entities.
        self.api.async_get_activities.return_value = load_fixture("schedules.json")["activities"]
        del self.dashboard["appliances"][0]["climateZones"][0]["setPointMax"]
        entry = await self._setup()
        self.assertIsNone(self._entity_id("number", "activity_1_temperature"))
        await self.hass.config_entries.async_remove(entry.entry_id)
        await self.hass.async_block_till_done()

        self.dashboard["appliances"][0]["climateZones"][0]["setPointMax"] = 30.0
        await self._setup()
        home_id = self._entity_id("number", "activity_1_temperature")
        sleep_id = self._entity_id("number", "activity_2_temperature")
        home_entity = self._number_entity(home_id)
        for bad_val, expected_key in (
            (35.0, "activity_temperature_out_of_range"),
            (float("nan"), "activity_temperature_out_of_range"),
            (20.2, "value_not_multiple_of_step"),
        ):
            with self.subTest(bad_val=bad_val), self.assertRaises(ServiceValidationError) as err:
                await home_entity.async_set_native_value(bad_val)
            self.assertEqual(err.exception.translation_key, expected_key)
        self.api.async_set_heating_activities.assert_not_awaited()

        # If a sibling heating activity loses its temperature, both go unavailable.
        self.api.async_get_activities.return_value = incomplete
        self.clock.return_value += SCHEDULE_INTERVAL_SECONDS
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(home_id).state, STATE_UNAVAILABLE)
        self.assertEqual(self.hass.states.get(sleep_id).state, STATE_UNAVAILABLE)
        with self.assertRaises(HomeAssistantError) as unavail:
            await home_entity.async_set_native_value(20.0)
        self.assertEqual(unavail.exception.translation_key, "activities_unavailable")


class PreheatSwitchTest(HeatingControlsTestCase):
    """Test multi-zone preheat gating, serialization, overlay, and expiry."""

    def _enable_two_zones(self, first_enabled: bool = True, second_enabled: bool = True) -> None:
        appliance = self.dashboard["appliances"][0]
        appliance["capabilityPreHeat"] = True
        first = appliance["climateZones"][0]
        first["preHeat"] = {"enabled": first_enabled, "active": False}
        second = deepcopy(first)
        second["climateZoneId"] = OTHER_ZONE_ID
        second["name"] = "Second Climate Zone"
        second["preHeat"] = {"enabled": second_enabled, "active": True}
        appliance["climateZones"].append(second)

    async def test_unsupported_or_non_bool_capability_creates_no_switch(self) -> None:
        """Require capabilityPreHeat to be strictly True and enabled to be bool."""
        for cap, preheat in (
            (False, {"enabled": True, "active": False}),
            ("true", {"enabled": True, "active": False}),
            (True, {"enabled": 1, "active": False}),
        ):
            with self.subTest(cap=cap, preheat=preheat):
                self.dashboard["appliances"][0]["capabilityPreHeat"] = cap
                self.dashboard["appliances"][0]["climateZones"][0]["preHeat"] = preheat
                entry = await self._setup()
                self.assertIsNone(self._entity_id("switch", "preheat"))
                await self.hass.config_entries.async_remove(entry.entry_id)
                await self.hass.async_block_till_done()

    async def test_multi_zone_stale_read_sibling_refresh_and_same_tick(self) -> None:
        """Keep sibling overlays refreshed, guard same-tick polls, and ignore non-bool."""
        self._enable_two_zones(True, True)
        await self._setup()
        first_sw = self._entity_id("switch", "preheat", ZONE_ID)
        second_sw = self._entity_id("switch", "preheat", OTHER_ZONE_ID)
        self.assertEqual(self.hass.states.get(first_sw).state, STATE_ON)
        self.assertEqual(self.hass.states.get(second_sw).state, STATE_ON)
        self.assertFalse(self.hass.states.get(first_sw).attributes["active"])
        self.assertTrue(self.hass.states.get(second_sw).attributes["active"])

        # Z1 off at t=0, Z2 off at t=110 -> Z1's overlay must stay refreshed at t=125.
        await self._set_switch(first_sw, SERVICE_TURN_OFF)
        self.clock.return_value += 110.0
        await self._set_switch(second_sw, SERVICE_TURN_OFF)
        self.assertEqual(
            self.api.async_set_pre_heat.await_args_list[-1].args,
            (APPLIANCE_ID, {ZONE_ID: False, OTHER_ZONE_ID: False}),
        )
        self.clock.return_value += 15.0
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(first_sw).state, STATE_OFF)
        self.assertEqual(self.hass.states.get(second_sw).state, STATE_OFF)

        # Non-bool 0 from dashboard must not clear the overlay.
        self.dashboard["appliances"][0]["climateZones"][0]["preHeat"]["enabled"] = 0
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(first_sw).state, STATE_OFF)
        self.dashboard["appliances"][0]["climateZones"][0]["preHeat"]["enabled"] = True

        # After settle window expires from t=110, dashboard wins again.
        self.clock.return_value += PREHEAT_SETTLE_SECONDS
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(first_sw).state, STATE_ON)
        self.assertEqual(self.hass.states.get(second_sw).state, STATE_ON)

        # Same-tick write landing during an in-flight poll (even matching True) is preserved.
        async def write_during_curve_read(zone_id: str) -> dict:
            if zone_id == ZONE_ID:
                await self._set_switch(first_sw, SERVICE_TURN_OFF)
            return deepcopy(self.curve)

        self.clock.return_value += SCHEDULE_INTERVAL_SECONDS
        self.api.async_get_heating_curve.side_effect = write_during_curve_read
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(first_sw).state, STATE_OFF)

        # Once a newer dashboard confirms False, overlay clears so an app change to True shows.
        self.api.async_get_heating_curve.side_effect = None
        self.dashboard["appliances"][0]["climateZones"][0]["preHeat"]["enabled"] = False
        self.clock.return_value += 30.0
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(first_sw).state, STATE_OFF)

        self.dashboard["appliances"][0]["climateZones"][0]["preHeat"]["enabled"] = True
        self.clock.return_value += 30.0
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(first_sw).state, STATE_ON)

    async def test_concurrent_zones_rejection_and_capability_loss(self) -> None:
        """Serialize appliance writes, handle rejections, and go unavailable on lost data."""
        self._enable_two_zones(True, True)
        await self._setup()
        first_sw = self._entity_id("switch", "preheat", ZONE_ID)
        second_sw = self._entity_id("switch", "preheat", OTHER_ZONE_ID)
        entered = asyncio.Event()
        release = asyncio.Event()
        payloads = []

        async def slow_preheat(appliance_id: str, enabled_by_zone: dict[str, bool]) -> None:
            payloads.append(dict(enabled_by_zone))
            if len(payloads) == 1:
                entered.set()
                await release.wait()

        self.api.async_set_pre_heat.side_effect = slow_preheat
        first = asyncio.create_task(self._set_switch(first_sw, SERVICE_TURN_OFF))
        await entered.wait()
        second = asyncio.create_task(self._set_switch(second_sw, SERVICE_TURN_OFF))
        await asyncio.sleep(0)
        self.assertEqual(len(payloads), 1)
        release.set()
        await asyncio.gather(first, second)
        self.assertEqual(
            payloads,
            [
                {ZONE_ID: False, OTHER_ZONE_ID: True},
                {ZONE_ID: False, OTHER_ZONE_ID: False},
            ],
        )

        # Rejected write leaves confirmed values unchanged for the next write.
        self.api.async_set_pre_heat.side_effect = cloud_response_error(500)
        with self.assertRaises(ClientResponseError):
            await self._set_switch(first_sw, SERVICE_TURN_ON)
        self.assertEqual(self.hass.states.get(first_sw).state, STATE_OFF)
        self.api.async_set_pre_heat.side_effect = None
        await self._set_switch(second_sw, SERVICE_TURN_ON)
        self.assertEqual(
            self.api.async_set_pre_heat.await_args_list[-1].args,
            (APPLIANCE_ID, {ZONE_ID: False, OTHER_ZONE_ID: True}),
        )

        # Transient dashboard outage refuses preheat writes rather than echoing stale siblings.
        self.api.async_set_pre_heat.reset_mock()
        self.api.async_get_dashboard.side_effect = TimeoutError()
        await self.coordinator.async_refresh()
        with self.assertRaises(HomeAssistantError) as outage:
            await self._set_switch(first_sw, SERVICE_TURN_ON)
        self.assertEqual(outage.exception.translation_key, "preheat_unavailable")
        self.api.async_set_pre_heat.assert_not_awaited()
        self.api.async_get_dashboard.side_effect = lambda: deepcopy(self.dashboard)

        # Capability flipping to False marks both switches unavailable.
        self.dashboard["appliances"][0]["capabilityPreHeat"] = False
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(first_sw).state, STATE_UNAVAILABLE)
        self.assertEqual(self.hass.states.get(second_sw).state, STATE_UNAVAILABLE)

        # Missing sibling preheat state also marks switch unavailable.
        self.dashboard["appliances"][0]["capabilityPreHeat"] = True
        self.clock.return_value += PREHEAT_SETTLE_SECONDS
        self.dashboard["appliances"][0]["climateZones"][1]["preHeat"] = {}
        await self.coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(first_sw).state, STATE_UNAVAILABLE)
