"""Verify climate controls and their visible Home Assistant state."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import create_autospec, patch

from homeassistant.const import ATTR_ENTITY_ID, ATTR_TEMPERATURE, STATE_UNAVAILABLE
from homeassistant.helpers import entity_registry

from custom_components.remeha_home_hitmarten.api import RemehaHomeAPI
from custom_components.remeha_home_hitmarten.climate import RemehaHomeClimateEntity
from custom_components.remeha_home_hitmarten.const import DOMAIN
from custom_components.remeha_home_hitmarten.coordinator import RemehaHomeUpdateCoordinator
from remeha_fixtures import HomeAssistantTestCase, load_fixture, make_config_entry


class ClimateControlTest(HomeAssistantTestCase):
    """Run climate services against a synthetic dashboard."""

    async def load_zone(self, mode: str) -> None:
        """Start the zone on program two with independent data for later polls."""
        dashboard = self.api.async_get_dashboard.return_value
        zone = dashboard["appliances"][0]["climateZones"][0]
        zone["zoneMode"] = mode
        zone["activeHeatingClimateTimeProgramNumber"] = 2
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
