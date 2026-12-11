"""Verify Remeha Home coordinator updates without a cloud connection."""

from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from aiohttp import ContentTypeError, ServerTimeoutError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.remeha_home_hitmarten.coordinator import RemehaHomeUpdateCoordinator
from remeha_fixtures import (
    CLOUD_ERROR_MARKER,
    cloud_response_error,
    dashboard_unauthorized_error,
    mock_remeha_api,
)


class CoordinatorRefreshTest(IsolatedAsyncioTestCase):
    """Test a refresh with simulated dashboard, technical and consumption responses."""

    async def asyncSetUp(self) -> None:
        """Start with an isolated Home Assistant instance and a mocked API."""
        config_dir = self.enterContext(TemporaryDirectory())
        hass = HomeAssistant(config_dir)
        self.api = mock_remeha_api()
        self.coordinator = RemehaHomeUpdateCoordinator(hass, self.api)
        self.addAsyncCleanup(self.coordinator.async_shutdown)

    async def test_refresh_builds_device_and_zone_data(self) -> None:
        """Expose the appliance, both zones and the energy readings after polling."""
        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "DEBUG") as logs:
            await self.coordinator.async_refresh()

        log_output = "\n".join(logs.output)
        self.assertIn("Dashboard appliance count is 1", log_output)
        self.assertIn("Technical information request succeeded", log_output)
        self.assertIn("Consumption record count is 1", log_output)
        for marker in (
            "test-appliance",
            "test-climate-zone",
            "Test Home",
            "synthetic-gateway-serial",
            "synthetic-consumption-value",
        ):
            self.assertNotIn(marker, log_output)

        self.assertTrue(self.coordinator.last_update_success)
        self.api.async_get_dashboard.assert_awaited_once_with()
        self.api.async_get_appliance_technical_information.assert_awaited_once_with(
            "test-appliance"
        )
        self.api.async_get_consumption_data_for_today.assert_awaited_once_with(
            "test-appliance"
        )

        appliance = self.coordinator.get_by_id("test-appliance")
        climate_zone = self.coordinator.get_by_id("test-climate-zone")
        hot_water_zone = self.coordinator.get_by_id("test-hot-water-zone")
        self.assertEqual(climate_zone["roomTemperature"], 19.5)
        self.assertEqual(hot_water_zone["dhwTemperature"], 51.0)
        consumption = appliance["consumptionData"]
        self.assertEqual(consumption["energyConsumptionCHElectric"], 2.5)
        self.assertEqual(consumption["energyConsumptionCHNaturalGas"], 1.5)

    async def test_refresh_logs_only_safe_details_for_optional_data(self) -> None:
        """Keep polling when consumption fails and the gateway is missing."""
        self.api.async_get_consumption_data_for_today.side_effect = cloud_response_error(503)
        self.api.async_get_appliance_technical_information.return_value[
            "internetConnectedGateways"
        ] = []

        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "WARNING") as logs:
            await self.coordinator.async_refresh()

        self.assertTrue(self.coordinator.last_update_success)
        log_output = "\n".join(logs.output)
        self.assertIn("Consumption request returned HTTP 503", log_output)
        self.assertIn("No gateways found", log_output)
        self.assertNotIn(CLOUD_ERROR_MARKER, log_output)
        self.assertNotIn("test-appliance", log_output)

    async def test_refresh_logs_only_status_on_technical_information_error(self) -> None:
        """Omit the URL and response message when a required request fails."""
        self.api.async_get_appliance_technical_information.side_effect = cloud_response_error(500)

        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "ERROR") as logs:
            await self.coordinator.async_refresh()

        self.assertFalse(self.coordinator.last_update_success)
        log_output = "\n".join(logs.output)
        self.assertIn("HTTP 500", log_output)
        self.assertNotIn(CLOUD_ERROR_MARKER, log_output)

    async def test_undecodable_consumption_response_preserves_cached_data(self) -> None:
        """Keep the last consumption readings when HTTP 200 contains the wrong content."""
        await self.coordinator.async_refresh()
        self.coordinator.appliance_last_consumption_data_update.clear()
        response_error = cloud_response_error(200)
        self.api.async_get_consumption_data_for_today.side_effect = ContentTypeError(
            response_error.request_info, (), status=200, message=CLOUD_ERROR_MARKER
        )

        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "WARNING") as logs:
            await self.coordinator.async_refresh()

        self.assertTrue(self.coordinator.last_update_success)
        consumption = self.coordinator.get_by_id("test-appliance")["consumptionData"]
        self.assertEqual(consumption["energyConsumptionCHElectric"], 2.5)
        log_output = "\n".join(logs.output)
        self.assertIn("Could not decode consumption response as JSON", log_output)
        self.assertNotIn(CLOUD_ERROR_MARKER, log_output)

    async def test_read_timeout_keeps_timeout_classification(self) -> None:
        """Report a response-body timeout without forwarding raw exception text."""
        self.api.async_get_dashboard.side_effect = ServerTimeoutError(CLOUD_ERROR_MARKER)

        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "ERROR") as logs:
            await self.coordinator.async_refresh()

        self.assertFalse(self.coordinator.last_update_success)
        self.assertIsInstance(self.coordinator.last_exception, TimeoutError)
        self.assertEqual(str(self.coordinator.last_exception), "Cloud request timed out")
        self.assertIn("Timeout fetching", "\n".join(logs.output))
        self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))

    async def test_unauthorized_refresh_reports_auth_failure(self) -> None:
        """Mark expired credentials as an authentication failure for Home Assistant."""
        self.api.async_get_dashboard.side_effect = dashboard_unauthorized_error()

        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, level="ERROR"):
            await self.coordinator.async_refresh()

        self.assertFalse(self.coordinator.last_update_success)
        self.assertIsInstance(self.coordinator.last_exception, ConfigEntryAuthFailed)
