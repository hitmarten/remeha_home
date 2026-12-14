"""Verify clock programs, their visible schedules and operational status entities."""

import asyncio
from copy import deepcopy
from unittest.mock import patch

from homeassistant.core import State
from homeassistant.helpers import entity_registry

from custom_components.remeha_home_hitmarten.const import DOMAIN
from custom_components.remeha_home_hitmarten.coordinator import RemehaHomeUpdateCoordinator
from remeha_fixtures import (
    CLOUD_ERROR_MARKER,
    HomeAssistantTestCase,
    cloud_response_error,
    load_fixture,
    make_config_entry,
)

HEATING = "test-climate-zone_activeHeatingClimateTimeProgramNumber"
HOT_WATER = "test-hot-water-zone_activeDwhTimeProgramNumber"
PRESSURE_PROBLEM = "test-appliance_waterPressureOK"


def entry(time: str, mode: str | None, setpoint: float | None) -> dict:
    """Build one expected schedule entry."""
    return {"time": time, "mode": mode, "setpoint": setpoint}


class LoadedEntryTestCase(HomeAssistantTestCase):
    """Load a dashboard that each test can change between polls."""

    async def asyncSetUp(self) -> None:
        """Control the polling clock and keep the served dashboard editable."""
        await super().asyncSetUp()
        await self.hass.config.async_set_time_zone("Europe/Amsterdam")
        self.clock = self.enterContext(
            patch(f"{RemehaHomeUpdateCoordinator.__module__}.monotonic", return_value=0)
        )
        self.dashboard = load_fixture("dashboard.json")
        self.appliance = self.dashboard["appliances"][0]
        self.climate_zone = self.appliance["climateZones"][0]
        self.hot_water_zone = self.appliance["hotWaterZones"][0]
        self.api.async_get_dashboard.side_effect = lambda: deepcopy(self.dashboard)

    async def load(self) -> None:
        """Set up the integration with the current dashboard."""
        config_entry = make_config_entry("Test Home", minor_version=2)
        await self.hass.config_entries.async_add(config_entry)
        await self.hass.async_block_till_done()
        self.coordinator = self.hass.data[DOMAIN][config_entry.entry_id]["coordinator"]

    async def poll(self, seconds: int = 60) -> None:
        """Advance the polling clock and refresh."""
        self.clock.return_value += seconds
        await self.coordinator.async_refresh()
        self.assertTrue(self.coordinator.last_update_success)

    def state(self, unique_id: str, platform: str = "sensor") -> State | None:
        """Find a state through the entity's unique ID."""
        entity_id = entity_registry.async_get(self.hass).async_get_entity_id(
            platform, DOMAIN, f"{DOMAIN}_{unique_id}"
        )
        return self.hass.states.get(entity_id) if entity_id else None

    def schedule(self, unique_id: str) -> dict | None:
        """Return the published schedule."""
        return self.state(unique_id).attributes["schedule"]


class ClockProgramTest(LoadedEntryTestCase):
    """Publish the active week and keep it current without extra requests."""

    async def test_heating_week(self) -> None:
        """Order the week from Monday and carry each day's last activity over midnight."""
        await self.load()
        self.assertEqual(self.state(HEATING).state, "1")
        self.api.async_get_activities.assert_awaited_once_with("test-climate-zone")
        climate = self.state("test-climate-zone", "climate")
        self.assertIn("heat_cool", climate.attributes["hvac_modes"])
        self.assertEqual(
            list(self.schedule(HEATING).items()),
            [
                (
                    "monday",
                    [
                        entry("00:00", "Sleep", 17.0),
                        entry("06:30", "Home", 21.5),
                        entry("22:30", "Sleep", 17.0),
                    ],
                ),
                ("tuesday", [entry("00:00", "Sleep", 17.0)]),
                ("wednesday", [entry("00:00", "Home", 20.0)]),
                ("thursday", [entry("00:00", "Home", 20.0)]),
                ("friday", [entry("00:00", "Home", 20.0)]),
                ("saturday", [entry("00:00", "Home", 20.0)]),
                (
                    "sunday",
                    [
                        entry("00:00", "Home", 20.0),
                        entry("08:00", "Home", 20.0),
                        entry("22:00", "Sleep", 17.0),
                    ],
                ),
            ],
        )

    async def test_hot_water_setpoints(self) -> None:
        """Use the zone's setpoints at each read and leave Eco empty for a combi."""
        await self.load()
        for changes, comfort, eco in (
            ({}, 55.0, 45.0),
            ({"comfortSetPoint": 60.0}, 60.0, 45.0),
            ({"dhwType": "Combi"}, 60.0, None),
        ):
            with self.subTest(changes=changes):
                self.hot_water_zone.update(changes)
                await self.poll(900)
                self.assertEqual(
                    self.schedule(HOT_WATER)["monday"],
                    [
                        entry("00:00", "Eco", eco),
                        entry("05:00", "Comfort", comfort),
                        entry("23:00", "Eco", eco),
                    ],
                )

    async def test_schedule_is_excluded_from_recorder(self) -> None:
        """Mark only the large attribute as unrecorded."""
        await self.load()
        for unique_id in (HEATING, HOT_WATER):
            unrecorded = self.state(unique_id).state_info["unrecorded_attributes"]
            self.assertIn("schedule", unrecorded)

    async def test_reads_are_cached_until_the_program_changes(self) -> None:
        """Read every 15 minutes, or on the poll that reports another program."""
        await self.load()
        read = self.api.async_get_heating_time_program
        await self.poll(899)
        read.assert_awaited_once_with("test-climate-zone", 1)

        other = load_fixture("schedules.json")["heating"]
        other["timeProgramNumber"] = 2
        other["switchPoints"] = [{"day": 2, "time": "07:00", "activity": 1}]
        read.return_value = other
        self.climate_zone["activeHeatingClimateTimeProgramNumber"] = 2
        await self.poll(0)
        read.assert_awaited_with("test-climate-zone", 2)
        self.assertEqual(self.state(HEATING).state, "2")
        self.assertEqual(self.schedule(HEATING)["monday"], [entry("00:00", "Home", 20.0)])

        # Program two reused the activities from the first read at t=0.
        # Refresh both at t=900 so the data cannot drift another 15 minutes.
        self.assertEqual(read.await_count, 2)
        self.assertEqual(self.api.async_get_activities.await_count, 1)
        await self.poll(1)
        self.assertEqual(read.await_count, 3)
        self.assertEqual(self.api.async_get_activities.await_count, 2)

    async def test_mismatched_program_is_never_relabelled(self) -> None:
        """A delayed response for program one cannot populate program two."""
        await self.load()
        self.climate_zone["activeHeatingClimateTimeProgramNumber"] = 2
        self.hot_water_zone["activeDwhTimeProgramNumber"] = 2
        await self.poll()
        for sensor in (HEATING, HOT_WATER):
            self.assertEqual(self.state(sensor).state, "2")
            self.assertIsNone(self.schedule(sensor))

        heating = self.api.async_get_heating_time_program.return_value
        water = self.api.async_get_hot_water_time_program.return_value
        heating["timeProgramNumber"] = water["timeProgramNumber"] = 2
        await self.poll(900)
        known = [self.schedule(sensor) for sensor in (HEATING, HOT_WATER)]
        self.assertTrue(all(known))

        del heating["timeProgramNumber"]
        water["timeProgramNumber"] = 1
        heating["switchPoints"] = water["switchPoints"] = []
        await self.poll(900)
        self.assertEqual([self.schedule(sensor) for sensor in (HEATING, HOT_WATER)], known)

    async def test_failed_reads_keep_only_the_same_program(self) -> None:
        """Keep polling the thermostat without showing a schedule for another program."""
        await self.load()
        known = self.schedule(HEATING)
        read = self.api.async_get_heating_time_program
        malformed = load_fixture("schedules.json")["heating"]
        malformed["switchPoints"][0]["time"] = None
        read.side_effect = [
            cloud_response_error(503),
            TimeoutError(CLOUD_ERROR_MARKER),
            malformed,
            cloud_response_error(404),
        ]
        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "WARNING") as logs:
            for temperature in (20.5, 21.0, 21.5):
                self.climate_zone["roomTemperature"] = temperature
                await self.poll(900)
                self.assertEqual(self.schedule(HEATING), known)
                climate = self.state("test-climate-zone", "climate")
                self.assertEqual(climate.attributes["current_temperature"], temperature)

            self.climate_zone["activeHeatingClimateTimeProgramNumber"] = 2
            await self.poll()
            await self.poll()
        self.assertEqual(read.await_count, 5)
        self.assertEqual(self.state(HEATING).state, "2")
        self.assertIsNone(self.schedule(HEATING))
        self.assertEqual(len(logs.output), 4)
        self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))

    async def test_unconfirmed_program_hides_the_previous_schedule(self) -> None:
        """Selecting a program during an outage must not relabel the cached week."""
        await self.load()
        climate = self.state("test-climate-zone", "climate")
        self.api.async_get_dashboard.side_effect = TimeoutError(CLOUD_ERROR_MARKER)
        await self.hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": climate.entity_id, "preset_mode": "clock_program_2"},
            blocking=True,
        )
        await self.poll()
        self.assertEqual(self.state(HEATING).state, "2")
        self.assertIsNone(self.schedule(HEATING))

    async def test_slow_schedule_does_not_hold_up_the_thermostat(self) -> None:
        """Give up on the schedule and publish the new room temperature."""
        await self.load()
        known = self.schedule(HEATING)

        async def never_respond(zone_id: str, program: int) -> None:
            await asyncio.Event().wait()

        self.api.async_get_heating_time_program.side_effect = never_respond
        self.climate_zone["roomTemperature"] = 21.0
        module = RemehaHomeUpdateCoordinator.__module__
        with (
            patch(f"{module}.SCHEDULE_TIMEOUT_SECONDS", 0.01),
            self.assertLogs(module, "WARNING") as logs,
        ):
            await self.poll(900)
        self.assertIn("Schedule request timed out", logs.output[0])
        climate = self.state("test-climate-zone", "climate")
        self.assertEqual(climate.attributes["current_temperature"], 21.0)
        self.assertEqual(self.schedule(HEATING), known)

    async def test_incomplete_schedule_data(self) -> None:
        """Leave unknown activities empty, but reject points that cannot be placed."""
        await self.load()
        read = self.api.async_get_heating_time_program
        read.return_value = {"timeProgramNumber": 1, "switchPoints": [{"day": 1, "time": "06:30", "activity": 9}]}
        await self.poll(900)
        self.assertEqual(self.schedule(HEATING)["monday"][1], entry("06:30", None, None))

        read.return_value = {"timeProgramNumber": 1, "switchPoints": None}
        await self.poll(900)
        empty = self.schedule(HEATING)
        self.assertEqual(len(empty), 7)
        self.assertFalse(any(empty.values()))

        for point in ({"time": "06:30"}, {"day": 7, "time": "06:30"}, {"day": 1, "time": "25:00"}):
            read.return_value = {"timeProgramNumber": 1, "switchPoints": [{**point, "activity": 1}]}
            with (
                self.subTest(point=point),
                self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "WARNING"),
            ):
                await self.poll(900)
                self.assertEqual(self.schedule(HEATING), empty)

    async def test_zone_without_hot_water_program(self) -> None:
        """Skip the sensor and its request when no program is reported."""
        del self.hot_water_zone["activeDwhTimeProgramNumber"]
        await self.load()
        self.assertIsNone(self.state(HOT_WATER))
        self.api.async_get_hot_water_time_program.assert_not_called()

    async def test_next_switch_time_is_local(self) -> None:
        """Ignore the misleading Z suffix in winter and summer, and hide unset times."""
        await self.load()
        for reported, published in (
            ("2025-01-15T21:00:00Z", "2025-01-15T20:00:00+00:00"),
            ("2025-07-15T21:00:00Z", "2025-07-15T19:00:00+00:00"),
            ("0001-01-01T00:00:00Z", "unknown"),
            (None, "unknown"),
        ):
            with self.subTest(reported=reported):
                self.climate_zone["nextSwitchTime"] = reported
                await self.poll()
                self.assertEqual(self.state("test-climate-zone_nextSwitchTime").state, published)


class OperationalStatusTest(LoadedEntryTestCase):
    """Show the appliance and zone status reported by Remeha."""

    async def test_status_follows_dashboard(self) -> None:
        """Distinguish a temporary override, errors and a lost connection."""
        await self.load()
        self.assertEqual(self.state("test-climate-zone_zoneMode").state, "Scheduling")
        self.assertEqual(self.state("test-appliance_errorStatus").state, "Running")
        self.assertEqual(self.state("test-appliance_applianceOnline", "binary_sensor").state, "on")

        self.climate_zone["zoneMode"] = "TemporaryOverride"
        self.appliance.update(errorStatus="Error", applianceOnline=False)
        await self.poll()
        self.assertEqual(self.state("test-climate-zone_zoneMode").state, "TemporaryOverride")
        self.assertEqual(self.state("test-climate-zone", "climate").state, "auto")
        self.assertEqual(self.state("test-appliance_errorStatus").state, "Error")
        self.assertEqual(self.state("test-appliance_applianceOnline", "binary_sensor").state, "off")

    async def test_water_pressure_problem(self) -> None:
        """Only report a problem while there is a measured pressure."""
        await self.load()
        for pressure, pressure_ok, expected in (
            (1.6, True, "off"),
            (0.4, False, "on"),
            (None, False, "unknown"),
            (1.6, None, "unknown"),
        ):
            with self.subTest(pressure=pressure, pressure_ok=pressure_ok):
                self.appliance.update(waterPressure=pressure, waterPressureOK=pressure_ok)
                await self.poll()
                self.assertEqual(self.state(PRESSURE_PROBLEM, "binary_sensor").state, expected)

    async def test_no_water_pressure_problem_sensor_without_pressure(self) -> None:
        """An appliance with only an analog gauge must not show a false problem."""
        self.appliance.update(waterPressure=None, waterPressureOK=False)
        await self.load()
        self.assertIsNone(self.state(PRESSURE_PROBLEM, "binary_sensor"))
