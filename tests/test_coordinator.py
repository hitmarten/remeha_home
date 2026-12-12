"""Verify Remeha Home coordinator updates without a cloud connection."""

from datetime import date
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from aiohttp import ClientConnectionError, ClientPayloadError, ContentTypeError, ServerTimeoutError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.remeha_home_hitmarten.coordinator import RemehaHomeUpdateCoordinator
from remeha_fixtures import (
    CLOUD_ERROR_MARKER,
    cloud_response_error,
    dashboard_unauthorized_error,
    load_fixture,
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
        self.clock = self.enterContext(
            patch(f"{RemehaHomeUpdateCoordinator.__module__}.monotonic", return_value=0)
        )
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
        self.clock.return_value += 900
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

    async def test_consecutive_failures_reset_only_on_success(self) -> None:
        """Share the limit across transient errors and reset it on a fresh snapshot."""
        await self.coordinator.async_refresh()
        recovered = load_fixture("dashboard.json")
        self.api.async_get_dashboard.side_effect = [
            cloud_response_error(429),
            TimeoutError(),
            recovered,
            ClientConnectionError(CLOUD_ERROR_MARKER),
            cloud_response_error(403),
            ServerTimeoutError(CLOUD_ERROR_MARKER),
            cloud_response_error(500),
        ]
        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "DEBUG") as logs:
            for _ in range(5):
                await self.coordinator.async_refresh()
                self.assertTrue(self.coordinator.last_update_success)
            for _ in range(2):
                await self.coordinator.async_refresh()
                self.assertFalse(self.coordinator.last_update_success)
                self.assertIsInstance(self.coordinator.last_exception, UpdateFailed)
        self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))

    async def test_interrupted_response_body_uses_cached_snapshot(self) -> None:
        """A disconnect while reading JSON gets the same grace period as a timeout."""
        await self.coordinator.async_refresh()
        previous = self.coordinator.data
        self.api.async_get_dashboard.side_effect = ClientPayloadError(CLOUD_ERROR_MARKER)
        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "DEBUG") as logs:
            for _ in range(2):
                await self.coordinator.async_refresh()
                self.assertTrue(self.coordinator.last_update_success)
                self.assertIs(self.coordinator.data, previous)
            await self.coordinator.async_refresh()
        self.assertFalse(self.coordinator.last_update_success)
        self.assertIsInstance(self.coordinator.last_exception, UpdateFailed)
        self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))

    async def test_technical_failure_keeps_complete_snapshot(self) -> None:
        """A new appliance failing halfway through must not publish earlier changes."""
        await self.coordinator.async_refresh()
        previous = self.coordinator.data
        device = self.coordinator.get_device_info("test-appliance")
        dashboard = load_fixture("dashboard.json")
        first = dashboard["appliances"][0]
        first["houseName"] = "Changed home"
        first["climateZones"][0]["roomTemperature"] = 22.0
        dashboard["appliances"].append({"applianceId": "second-appliance"})
        self.api.async_get_dashboard.return_value = dashboard
        self.api.async_get_appliance_technical_information.side_effect = cloud_response_error(500)
        for _ in range(2):
            await self.coordinator.async_refresh()
            self.assertTrue(self.coordinator.last_update_success)
            self.assertIs(self.coordinator.data, previous)
            self.assertIsNone(self.coordinator.get_by_id("second-appliance"))
            self.assertIs(self.coordinator.get_device_info("test-appliance"), device)
            zone = self.coordinator.get_by_id("test-climate-zone")
            self.assertEqual(zone["roomTemperature"], 19.5)

        self.api.async_get_dashboard.side_effect = TimeoutError()
        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "ERROR"):
            await self.coordinator.async_refresh()
        self.assertFalse(self.coordinator.last_update_success)
        self.assertIsInstance(self.coordinator.last_exception, UpdateFailed)

    async def test_energy_failure_preserves_values_until_next_interval(self) -> None:
        """Keep updating climate and throttle failed energy reads just like successes."""
        await self.coordinator.async_refresh()
        read = self.api.async_get_consumption_data_for_today
        partial = load_fixture("consumption.json")
        producers = partial["data"][0]["producerPerformanceStatistics"]["producers"]
        producers[0]["energyConsumptionCH"] = 5.0
        del producers[1]["energyType"]
        failures = [
            TimeoutError(CLOUD_ERROR_MARKER),
            ClientConnectionError(CLOUD_ERROR_MARKER),
            cloud_response_error(503),
            {},
            {"data": [{"producerPerformanceStatistics": {}}]},
            partial,
        ]
        aggregate = load_fixture("consumption.json")
        del aggregate["data"][0]["producerPerformanceStatistics"]
        aggregate["data"][0]["heatingEnergyConsumed"] = 7.0
        read.side_effect = [*failures, aggregate]
        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "WARNING") as logs:
            for index in range(len(failures)):
                dashboard = load_fixture("dashboard.json")
                dashboard["appliances"][0]["climateZones"][0]["roomTemperature"] = 20 + index
                self.api.async_get_dashboard.return_value = dashboard
                self.clock.return_value = (index + 1) * 900
                await self.coordinator.async_refresh()
                self.assertTrue(self.coordinator.last_update_success)
                zone = self.coordinator.get_by_id("test-climate-zone")
                self.assertEqual(zone["roomTemperature"], 20 + index)
                energy = self.coordinator.get_by_id("test-appliance")["consumptionData"]
                self.assertEqual(energy["energyConsumptionCHElectric"], 2.5)
                self.clock.return_value += 899
                await self.coordinator.async_refresh()
                self.assertEqual(read.await_count, index + 2)
        self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))

        self.clock.return_value += 1
        await self.coordinator.async_refresh()
        energy = self.coordinator.get_by_id("test-appliance")["consumptionData"]
        self.assertEqual(energy["heatingEnergyConsumed"], 7.0)
        self.assertEqual(energy["energyConsumptionCHElectric"], 2.5)
        self.assertEqual(energy["energyConsumptionCHNaturalGas"], 1.5)

    async def test_partial_energy_readings_reset_on_new_day(self) -> None:
        """Keep omitted fields for today, honor explicit zeros and start tomorrow fresh."""
        calendar = self.enterContext(patch(f"{RemehaHomeUpdateCoordinator.__module__}.date"))
        calendar.today.return_value = date(2026, 1, 1)
        await self.coordinator.async_refresh()

        partial = load_fixture("consumption.json")
        record = partial["data"][0]
        del record["heatingEnergyConsumed"]
        electric, gas = record["producerPerformanceStatistics"]["producers"]
        del electric["energyConsumptionCH"]
        gas["energyConsumptionCH"] = 0.0
        self.api.async_get_consumption_data_for_today.return_value = partial
        self.clock.return_value += 900
        await self.coordinator.async_refresh()
        energy = self.coordinator.get_by_id("test-appliance")["consumptionData"]
        self.assertEqual(energy["heatingEnergyConsumed"], 4.0)
        self.assertEqual(energy["energyConsumptionCHElectric"], 2.5)
        self.assertEqual(energy["energyConsumptionCHNaturalGas"], 0.0)

        calendar.today.return_value = date(2026, 1, 2)
        self.clock.return_value += 900
        await self.coordinator.async_refresh()
        energy = self.coordinator.get_by_id("test-appliance")["consumptionData"]
        self.assertEqual(energy["heatingEnergyConsumed"], 0.0)
        self.assertEqual(energy["energyConsumptionCHElectric"], 0.0)

    async def test_unauthorized_secondary_reads_bypass_cached_dashboard(self) -> None:
        """Technical and consumption reads can also trigger reauthentication."""
        await self.coordinator.async_refresh()
        for read in (
            self.api.async_get_consumption_data_for_today,
            self.api.async_get_appliance_technical_information,
        ):
            with self.subTest(read=read):
                previous = self.coordinator.data
                self.coordinator.technical_info.clear()
                self.clock.return_value += 900
                read.side_effect = cloud_response_error(401)
                with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, "ERROR") as logs:
                    await self.coordinator.async_refresh()
                self.assertFalse(self.coordinator.last_update_success)
                self.assertIsInstance(self.coordinator.last_exception, ConfigEntryAuthFailed)
                self.assertIs(self.coordinator.data, previous)
                self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))
                read.side_effect = None
                await self.coordinator.async_refresh()

    async def test_unauthorized_refresh_reports_auth_failure(self) -> None:
        """Mark expired credentials as an authentication failure for Home Assistant."""
        self.api.async_get_dashboard.side_effect = dashboard_unauthorized_error()

        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, level="ERROR"):
            await self.coordinator.async_refresh()

        self.assertFalse(self.coordinator.last_update_success)
        self.assertIsInstance(self.coordinator.last_exception, ConfigEntryAuthFailed)
