"""Verify climate controls and their visible Home Assistant state."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest import IsolatedAsyncioTestCase
from unittest.mock import call, create_autospec, patch

from aiohttp import ClientConnectionError
from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, STATE_UNAVAILABLE
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry
import voluptuous as vol

from custom_components.remeha_home_hitmarten.api import RemehaHomeAPI
from custom_components.remeha_home_hitmarten.climate import RemehaHomeClimateEntity
from custom_components.remeha_home_hitmarten.const import DOMAIN
from custom_components.remeha_home_hitmarten.coordinator import RemehaHomeUpdateCoordinator
from remeha_fixtures import (
    CLOUD_ERROR_MARKER,
    HomeAssistantTestCase,
    cloud_response_error,
    load_fixture,
    make_config_entry,
)


class ClimateControlTest(HomeAssistantTestCase):
    """Run climate services against a synthetic dashboard."""

    async def load_zone(self, mode: str) -> None:
        """Start the zone on program two with independent data for later polls."""
        dashboard = self.api.async_get_dashboard.return_value
        zone = dashboard["appliances"][0]["climateZones"][0]
        zone["zoneMode"] = mode
        zone["activeHeatingClimateTimeProgramNumber"] = 2
        self.api.async_get_heating_time_program.return_value["timeProgramNumber"] = 2
        self.api.async_get_activities.return_value = [
            activity for activity in self.api.async_get_activities.return_value
            if activity["type"] == "Heating"
        ]
        entry = make_config_entry("Test Home", minor_version=2)
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()
        self.coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        self.entity_id = entity_registry.async_get(self.hass).async_get_entity_id(
            "climate", DOMAIN, f"{DOMAIN}_test-climate-zone"
        )
        self.api.async_get_dashboard.return_value = load_fixture("dashboard.json")
        self.api.reset_mock()

    async def call_climate(self, service: str, **kwargs: str) -> None:
        """Wait for a climate service to finish."""
        await self.hass.services.async_call(
            "climate", service, {ATTR_ENTITY_ID: self.entity_id, **kwargs}, blocking=True
        )

    def assert_zone(self, mode: str, preset: str, program: int) -> None:
        """Check the published state and the program used by future writes."""
        state = self.hass.states.get(self.entity_id)
        self.assertEqual(state.state, mode)
        self.assertEqual(state.attributes["preset_mode"], preset)
        zone = self.coordinator.get_by_id("test-climate-zone")
        self.assertEqual(zone["activeHeatingClimateTimeProgramNumber"], program)

    async def test_mode_rejection_restores_override(self) -> None:
        """Restore the exact zone mode even when two modes map to auto."""
        await self.load_zone("TemporaryOverride")
        error = TimeoutError()
        self.api.async_set_off.side_effect = error
        with self.assertRaises(TimeoutError) as raised:
            await self.call_climate("set_hvac_mode", hvac_mode="off")
        self.assertIs(raised.exception, error)
        self.assert_zone("auto", "clock_program_2", 2)
        zone = self.coordinator.get_by_id("test-climate-zone")
        self.assertEqual(zone["zoneMode"], "TemporaryOverride")

    async def test_overlapping_rejections_restore_manual_mode(self) -> None:
        """A second write must not roll back to the first write's rejected mode."""
        await self.load_zone("Manual")
        off_error = ConnectionError()
        auto_error = TimeoutError()

        async def reject_off(zone_id):
            await asyncio.sleep(0)
            raise off_error

        async def reject_auto(zone_id, program):
            await asyncio.sleep(0)
            raise auto_error

        self.api.async_set_off.side_effect = reject_off
        self.api.async_set_schedule.side_effect = reject_auto
        errors = await asyncio.gather(
            self.call_climate("set_hvac_mode", hvac_mode="off"),
            self.call_climate("set_hvac_mode", hvac_mode="auto"),
            return_exceptions=True,
        )
        self.assertEqual(errors, [off_error, auto_error])
        self.assert_zone("heat", "manual", 2)

    async def test_turn_on_waits_for_program_rollback(self) -> None:
        """Check frost protection and the active program after a pending write fails."""
        await self.load_zone("FrostProtection")
        error = ConnectionError()

        async def reject_program(zone_id, program):
            await asyncio.sleep(0)
            raise error

        self.api.async_activate_heating_time_program.side_effect = reject_program
        results = await asyncio.gather(
            self.call_climate("set_preset_mode", preset_mode="clock_program_3"),
            self.call_climate("turn_on"),
            return_exceptions=True,
        )
        self.assertEqual(results, [error, None])
        self.api.async_set_schedule.assert_awaited_once_with("test-climate-zone", 2)

    async def test_program_change_while_scheduled(self) -> None:
        """Changing programs in Auto only needs the activation request."""
        await self.load_zone("Scheduling")
        state = self.hass.states.get(self.entity_id)
        self.assertEqual(
            list(state.attributes["preset_modes"]),
            ["clock_program_1", "clock_program_2", "clock_program_3"],
        )
        await self.call_climate("set_preset_mode", preset_mode="clock_program_1")
        self.api.async_activate_heating_time_program.assert_awaited_once_with(
            "test-climate-zone", 1
        )
        self.api.async_set_schedule.assert_not_called()
        self.api.async_get_dashboard.assert_awaited_once_with()
        self.assert_zone("auto", "clock_program_1", 1)

    async def test_program_rejection_restores_mode_and_program(self) -> None:
        """A rejected activation must not proceed to scheduling."""
        await self.load_zone("Manual")
        error = ConnectionError()
        self.api.async_activate_heating_time_program.side_effect = error
        with self.assertRaises(ConnectionError) as raised:
            await self.call_climate("set_preset_mode", preset_mode="clock_program_3")
        self.assertIs(raised.exception, error)
        self.api.async_set_schedule.assert_not_called()
        self.assert_zone("heat", "manual", 2)

    async def test_partial_write_uses_fresh_dashboard(self) -> None:
        """A successful refresh takes precedence over both old and requested values."""
        await self.load_zone("Manual")
        self.api.async_set_schedule.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            await self.call_climate("set_preset_mode", preset_mode="clock_program_3")
        self.api.async_activate_heating_time_program.assert_awaited_once_with(
            "test-climate-zone", 3
        )
        self.api.async_set_schedule.assert_awaited_once_with("test-climate-zone", 3)
        self.api.async_get_dashboard.assert_awaited_once_with()
        self.assert_zone("auto", "clock_program_1", 1)

    async def test_partial_write_with_cached_refresh(self) -> None:
        """Keep the accepted program and discard the rejected mode until recovery."""
        await self.load_zone("FrostProtection")
        error = ConnectionError()
        self.api.async_set_schedule.side_effect = error
        self.api.async_get_dashboard.side_effect = TimeoutError()
        with self.assertRaises(ConnectionError) as raised:
            await self.call_climate("set_preset_mode", preset_mode="clock_program_3")
        self.assertIs(raised.exception, error)
        self.api.async_get_dashboard.assert_awaited_once_with()
        self.assert_zone("off", "anti_frost", 3)

        self.api.async_get_dashboard.side_effect = None
        await self.coordinator.async_refresh()
        self.assert_zone("auto", "clock_program_1", 1)

    async def test_partial_write_with_failed_dashboard(self) -> None:
        """Preserve the write error and recover on the next valid dashboard."""
        await self.load_zone("Manual")
        error = ConnectionError()
        self.api.async_set_schedule.side_effect = error
        self.api.async_get_dashboard.side_effect = ValueError()
        with (
            self.assertLogs(f"custom_components.{DOMAIN}.coordinator", "ERROR"),
            self.assertRaises(ConnectionError) as raised,
        ):
            await self.call_climate("set_preset_mode", preset_mode="clock_program_3")
        self.assertIs(raised.exception, error)
        self.api.async_get_dashboard.assert_awaited_once_with()
        self.assertEqual(self.hass.states.get(self.entity_id).state, STATE_UNAVAILABLE)
        zone = self.coordinator.get_by_id("test-climate-zone")
        self.assertEqual(zone["zoneMode"], "Manual")
        self.assertEqual(zone["activeHeatingClimateTimeProgramNumber"], 3)

        self.api.async_get_dashboard.side_effect = None
        await self.coordinator.async_refresh()
        self.assert_zone("auto", "clock_program_1", 1)

    async def test_partial_write_refresh_error_keeps_write_error(self) -> None:
        """A refresh exception must not hide the schedule error."""
        await self.load_zone("Manual")
        error = ConnectionError()
        self.api.async_set_schedule.side_effect = error
        with (
            patch.object(self.coordinator, "async_refresh", side_effect=TimeoutError()) as refresh,
            self.assertRaises(ConnectionError) as raised,
        ):
            await self.call_climate("set_preset_mode", preset_mode="clock_program_3")
        refresh.assert_awaited_once_with()
        self.assertIs(raised.exception, error)
        self.assert_zone("heat", "manual", 3)

    async def test_turn_on_resumes_active_program(self) -> None:
        """Use the active program instead of the frost protection setpoint."""
        await self.load_zone("FrostProtection")
        dashboard = self.api.async_get_dashboard.return_value
        zone = dashboard["appliances"][0]["climateZones"][0]
        zone["activeHeatingClimateTimeProgramNumber"] = 2
        await self.call_climate("turn_on")
        self.api.async_set_schedule.assert_awaited_once_with("test-climate-zone", 2)
        self.api.async_set_manual.assert_not_called()
        self.api.async_activate_heating_time_program.assert_not_called()
        self.assert_zone("auto", "clock_program_2", 2)

    async def test_rejected_turn_on_restores_frost_protection(self) -> None:
        """A failed turn-on leaves the zone off with its original program."""
        await self.load_zone("FrostProtection")
        self.api.async_set_schedule.side_effect = ConnectionError()
        with self.assertRaises(ConnectionError):
            await self.call_climate("turn_on")
        self.assert_zone("off", "anti_frost", 2)

    async def test_turn_on_preserves_other_modes(self) -> None:
        """Leave active zones, temporary overrides and unrecognized modes untouched."""
        await self.load_zone("Manual")
        for mode in ("Manual", "Scheduling", "TemporaryOverride", "Unknown"):
            with self.subTest(mode=mode):
                zone = self.coordinator.get_by_id("test-climate-zone")
                zone["zoneMode"] = mode
                self.coordinator.async_update_listeners()
                await self.call_climate("turn_on")
                self.assertEqual(self.api.mock_calls, [])
                self.assertEqual(zone["zoneMode"], mode)

    async def call_override(self, **kwargs) -> None:
        """Request a valid timed override unless a test replaces a field."""
        await self.hass.services.async_call(
            DOMAIN,
            "set_temporary_override",
            {
                ATTR_ENTITY_ID: self.entity_id,
                ATTR_TEMPERATURE: 21.5,
                "duration": "02:00:00",
                **kwargs,
            },
            blocking=True,
        )

    async def test_timed_override_spans_schedule_transition(self) -> None:
        """Send and publish the requested end even when the schedule changes earlier."""
        await self.load_zone("Scheduling")
        now = datetime(2025, 1, 15, 20, 30, tzinfo=UTC)
        refreshed = self.api.async_get_dashboard.return_value
        refreshed["appliances"][0]["climateZones"][0].update(
            zoneMode="TemporaryOverride",
            nextSwitchTime="2025-01-15T21:00:00",
            temporaryOverride={"endTime": "2025-01-15T22:30:00Z"},
        )
        with patch(f"{RemehaHomeClimateEntity.__module__}.dt_util.utcnow", return_value=now):
            await self.call_override()
        self.api.async_set_temporary_override.assert_awaited_once_with(
            "test-climate-zone", 21.5, now + timedelta(hours=2)
        )
        self.api.async_get_dashboard.assert_awaited_once_with()
        state = self.hass.states.get(self.entity_id)
        self.assertEqual(state.state, "auto")
        self.assertEqual(state.attributes["override_end_time"], "2025-01-15T22:30:00+00:00")

    async def test_timed_override_rejects_invalid_input(self) -> None:
        """Reject values outside the zone or duration limits before calling the cloud."""
        await self.load_zone("Scheduling")
        for temperature in (4.5, 30.5, "nan"):
            with (
                self.subTest(temperature=temperature),
                self.assertRaises(ServiceValidationError) as raised,
            ):
                await self.call_override(temperature=temperature)
            self.assertEqual(raised.exception.translation_key, "timed_override_temperature")
        for duration in ("00:00:59", "-01:00:00", {"days": 7, "seconds": 1}, "invalid"):
            with self.subTest(duration=duration), self.assertRaises(vol.Invalid):
                await self.call_override(duration=duration)
        self.assertEqual(self.api.mock_calls, [])

    async def test_timed_override_rejects_unsupported_zones(self) -> None:
        """Require a supported end time and Auto before writing to the appliance."""
        await self.load_zone("Scheduling")
        zone = self.coordinator.get_by_id("test-climate-zone")
        for mode, capability, error in (
            ("Scheduling", None, "timed_override_unsupported"),
            ("Scheduling", False, "timed_override_unsupported"),
            ("Manual", True, "timed_override_requires_auto"),
            ("FrostProtection", True, "timed_override_requires_auto"),
        ):
            zone.update(zoneMode=mode, capabilityTemporaryOverrideEndTime=capability)
            with (
                self.subTest(mode=mode, capability=capability),
                self.assertRaises(ServiceValidationError) as raised,
            ):
                await self.call_override()
            self.assertEqual(raised.exception.translation_key, error)
        self.assertEqual(self.api.mock_calls, [])

    async def test_timed_override_waits_for_mode_change(self) -> None:
        """Validate the confirmed mode after an overlapping write is rejected."""
        await self.load_zone("Manual")
        mode_error = ConnectionError()

        async def reject_auto(zone_id, program):
            await asyncio.sleep(0)
            raise mode_error

        self.api.async_set_schedule.side_effect = reject_auto
        errors = await asyncio.gather(
            self.call_climate("set_hvac_mode", hvac_mode="auto"),
            self.call_override(),
            return_exceptions=True,
        )
        self.assertIs(errors[0], mode_error)
        self.assertIsInstance(errors[1], ServiceValidationError)
        self.api.async_set_temporary_override.assert_not_called()

    async def test_override_end_time(self) -> None:
        """Publish active end times in UTC and hide unset or expired values."""
        await self.load_zone("TemporaryOverride")
        zone = self.coordinator.get_by_id("test-climate-zone")
        end_time = "2025-01-15T22:30:00+00:00"
        for mode, override, expected in (
            ("TemporaryOverride", {"endTime": "2025-01-15T22:30:00Z"}, end_time),
            ("TemporaryOverride", {"endTime": "2025-01-15T23:30:00+01:00"}, end_time),
            ("TemporaryOverride", {"endTime": "0001-01-01T00:00:00Z"}, None),
            ("TemporaryOverride", {"endTime": None}, None),
            ("TemporaryOverride", None, None),
            ("Scheduling", {"endTime": "2025-01-15T22:30:00Z"}, None),
        ):
            with self.subTest(mode=mode, override=override):
                zone.update(zoneMode=mode, temporaryOverride=override)
                self.coordinator.async_update_listeners()
                state = self.hass.states.get(self.entity_id)
                self.assertEqual(state.attributes["override_end_time"], expected)


class ClimateCoolingTest(HomeAssistantTestCase):
    """Offer Heat/Cool only on zones with confirmed cooling support."""

    async def load_zones(self, **zones: dict) -> None:
        """Start one appliance with a zone for each set of dashboard overrides."""
        appliance = self.api.async_get_dashboard.return_value["appliances"][0]
        template = appliance["climateZones"][0]
        self.zones = {
            zone_id: {**template, "climateZoneId": zone_id, "name": zone_id, **overrides}
            for zone_id, overrides in zones.items()
        }
        appliance["climateZones"] = list(self.zones.values())
        self.clock = self.enterContext(
            patch(f"{RemehaHomeUpdateCoordinator.__module__}.monotonic", return_value=0)
        )
        entry = make_config_entry("Test Home", minor_version=2)
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()
        self.coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]

    def entity_id(self, zone_id: str) -> str:
        """Look up the climate entity of a zone."""
        return entity_registry.async_get(self.hass).async_get_entity_id(
            "climate", DOMAIN, f"{DOMAIN}_{zone_id}"
        )

    def assert_cooling(self, zone_id: str, can_cool: bool) -> None:
        """Check how a zone in manual mode presents itself."""
        state = self.hass.states.get(self.entity_id(zone_id))
        modes = ["off", "heat", "auto"]
        if can_cool:
            modes.append("heat_cool")
        self.assertEqual(state.state, "heat_cool" if can_cool else "heat")
        self.assertEqual(state.attributes["hvac_modes"], modes)
        self.assertEqual(state.attributes["preset_mode"], "manual")

    async def test_mixed_zones_on_one_appliance(self) -> None:
        """Judge each zone by its own capability and activities."""
        self.api.async_get_dashboard.return_value["appliances"][0]["capabilityCooling"] = True

        async def read_activities(zone_id):
            kinds = ["Cooling", "Heating"] if zone_id == "by_activity" else ["Heating"]
            return [{"type": kind, "activityNumber": 1} for kind in kinds]

        self.api.async_get_activities.side_effect = read_activities
        await self.load_zones(
            by_capability={"zoneMode": "Manual", "capabilityCooling": True},
            by_activity={"zoneMode": "Manual", "capabilityCooling": False},
            heat_only={"zoneMode": "Manual", "capabilityCooling": False},
            unreported={"zoneMode": "Manual"},
        )
        self.assert_cooling("by_capability", True)
        self.assert_cooling("by_activity", True)
        self.assert_cooling("heat_only", False)
        self.assert_cooling("unreported", False)
        # Even a confirmed cooling zone needs activity names for its heating program.
        self.assertEqual(self.api.async_get_activities.await_args_list, [
            call("by_capability"), call("by_activity"), call("heat_only"), call("unreported")
        ])

    async def test_cooling_without_a_program(self) -> None:
        """Only fetch activities for an unscheduled zone if cooling is unconfirmed."""
        await self.load_zones(
            yes={"zoneMode": "Manual", "capabilityCooling": True,
                 "activeHeatingClimateTimeProgramNumber": None},
            check={"zoneMode": "Manual", "capabilityCooling": False,
                   "activeHeatingClimateTimeProgramNumber": None},
        )
        self.assert_cooling("yes", True)
        self.assert_cooling("check", True)
        await self.coordinator.async_refresh()
        self.api.async_get_activities.assert_awaited_once_with("check")
        self.api.async_get_heating_time_program.assert_not_called()

    async def test_missing_capability_keeps_confirmed_value(self) -> None:
        """Drop cooling only after the zone's activities rule it out."""
        await self.load_zones(zone={"zoneMode": "Manual", "capabilityCooling": True})
        self.zones["zone"]["capabilityCooling"] = None
        await self.coordinator.async_refresh()
        self.assert_cooling("zone", True)
        del self.zones["zone"]["capabilityCooling"]
        await self.coordinator.async_refresh()
        self.assert_cooling("zone", True)

        self.zones["zone"]["capabilityCooling"] = False
        self.api.async_get_activities.return_value = [{"activityNumber": 1, "type": "Heating"}]
        self.clock.return_value += 900
        self.api.async_get_activities.side_effect = TimeoutError()
        await self.coordinator.async_refresh()
        self.assert_cooling("zone", True)
        self.api.async_get_activities.side_effect = None
        self.clock.return_value += 900
        await self.coordinator.async_refresh()
        self.assert_cooling("zone", False)

    async def test_incomplete_activities_keep_confirmed_value(self) -> None:
        """Ride out failed and partial activity reads until a complete answer."""
        read = self.api.async_get_activities
        read.return_value = load_fixture("schedules.json")["activities"]
        await self.load_zones(zone={"zoneMode": "Manual", "capabilityCooling": False})
        self.assert_cooling("zone", True)

        self.clock.return_value += 899
        await self.coordinator.async_refresh()
        read.assert_awaited_once_with("zone")

        for result in (
            cloud_response_error(503),
            ClientConnectionError(CLOUD_ERROR_MARKER),
            TimeoutError(),
            ValueError(CLOUD_ERROR_MARKER),
            None,
            [],
            [{}],
            [{"type": None}, {"type": "Heating"}],
            [{"type": ""}],
            [{"type": "Unknown"}],
            {"message": CLOUD_ERROR_MARKER},
        ):
            with self.subTest(result=result):
                read.reset_mock()
                read.side_effect = [result]
                self.clock.return_value += 900
                with self.assertLogs(f"custom_components.{DOMAIN}", "DEBUG") as logs:
                    await self.coordinator.async_refresh()
                read.assert_awaited_once_with("zone")
                self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))
                self.assert_cooling("zone", True)

        read.side_effect = None
        read.return_value = [{"type": "Heating", "activityNumber": 1}]
        self.clock.return_value += 900
        await self.coordinator.async_refresh()
        self.assert_cooling("zone", False)

    async def test_cooling_survives_program_outage(self) -> None:
        """A missing program response must not prevent discovery from activities."""
        self.api.async_get_heating_time_program.side_effect = TimeoutError()
        await self.load_zones(zone={"zoneMode": "Manual", "capabilityCooling": False})
        self.assert_cooling("zone", True)
        self.api.async_get_activities.assert_awaited_once_with("zone")

    async def test_cooling_action(self) -> None:
        """Report active cooling in Auto and Heat/Cool, and Off during frost protection."""
        await self.load_zones(zone={"capabilityCooling": True})
        for mode, demand, action in (
            ("Scheduling", "ProducingCold", "cooling"),
            ("Manual", "RequestingCold", "cooling"),
            ("Manual", "ProducingHeat", "heating"),
            ("FrostProtection", "ProducingCold", "off"),
        ):
            with self.subTest(mode=mode, demand=demand):
                self.zones["zone"].update(zoneMode=mode, activeComfortDemand=demand)
                await self.coordinator.async_refresh()
                state = self.hass.states.get(self.entity_id("zone"))
                self.assertEqual(state.attributes["hvac_action"], action)

    async def test_manual_mode_and_temperature(self) -> None:
        """Keep automations that send heat working on a zone that can cool."""
        await self.load_zones(zone={"capabilityCooling": True})
        target = {ATTR_ENTITY_ID: self.entity_id("zone")}
        for mode in ("heat", "heat_cool"):
            with self.subTest(mode=mode):
                self.api.async_set_manual.reset_mock()
                self.zones["zone"]["zoneMode"] = "Scheduling"
                await self.coordinator.async_refresh()
                await self.hass.services.async_call(
                    "climate", "set_hvac_mode", {**target, "hvac_mode": mode}, blocking=True
                )
                self.api.async_set_manual.assert_awaited_once_with("zone", 20.0)
                self.assert_cooling("zone", True)

        await self.hass.services.async_call(
            "climate", "set_temperature", {**target, ATTR_TEMPERATURE: 24.0}, blocking=True
        )
        self.api.async_set_manual.assert_awaited_with("zone", 24.0)
        self.api.async_set_temporary_override.assert_not_called()


class ClimateTemperatureTest(IsolatedAsyncioTestCase):
    """Exercise mode-specific temperature changes with a mocked API."""

    def setUp(self) -> None:
        """Create a climate entity with a controllable zone mode."""
        self.api = create_autospec(RemehaHomeAPI, instance=True, spec_set=True)
        self.coordinator = create_autospec(
            RemehaHomeUpdateCoordinator, instance=True, spec_set=True
        )
        self.entity = RemehaHomeClimateEntity(
            self.api, self.coordinator, "test-climate-zone"
        )

    async def test_auto_temperature_uses_temporary_override(self) -> None:
        """Preserve the active schedule when changing the temperature in auto mode."""
        self.coordinator.get_by_id.return_value = {"zoneMode": "Scheduling"}

        await self.entity.async_set_temperature(**{ATTR_TEMPERATURE: 21.5})

        self.api.async_set_temporary_override.assert_awaited_once_with(
            "test-climate-zone", 21.5
        )
        self.api.async_set_manual.assert_not_called()
        self.coordinator.async_request_refresh.assert_awaited_once_with()

    async def test_manual_temperature_updates_setpoint(self) -> None:
        """Keep the zone in manual mode when changing its target temperature."""
        self.coordinator.get_by_id.return_value = {"zoneMode": "Manual"}

        await self.entity.async_set_temperature(**{ATTR_TEMPERATURE: 22.0})

        self.api.async_set_manual.assert_awaited_once_with("test-climate-zone", 22.0)
        self.api.async_set_temporary_override.assert_not_called()
        self.coordinator.async_request_refresh.assert_awaited_once_with()

    async def test_off_temperature_leaves_zone_unchanged(self) -> None:
        """Leave frost protection active when a target temperature is requested."""
        self.coordinator.get_by_id.return_value = {"zoneMode": "FrostProtection"}

        await self.entity.async_set_temperature(**{ATTR_TEMPERATURE: 21.5})

        self.assertIsNone(self.entity.native_target_temperature)
        self.assertEqual(self.api.mock_calls, [])
        self.coordinator.async_request_refresh.assert_not_called()
