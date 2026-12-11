"""Verify how climate entities dispatch target temperature changes."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import create_autospec

from homeassistant.const import ATTR_TEMPERATURE

from custom_components.remeha_home_hitmarten.api import RemehaHomeAPI
from custom_components.remeha_home_hitmarten.climate import RemehaHomeClimateEntity
from custom_components.remeha_home_hitmarten.coordinator import RemehaHomeUpdateCoordinator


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
