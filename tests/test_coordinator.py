"""Verify Remeha Home coordinator updates without a cloud connection."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import create_autospec

from aiohttp import ClientResponseError, RequestInfo
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.remeha_home_hitmarten.api import RemehaHomeAPI
from custom_components.remeha_home_hitmarten.const import DOMAIN
from custom_components.remeha_home_hitmarten.coordinator import RemehaHomeUpdateCoordinator

FIXTURES = Path(__file__).with_name("fixtures")


class CoordinatorRefreshTest(IsolatedAsyncioTestCase):
    """Test a refresh with simulated dashboard, technical and consumption responses."""

    async def asyncSetUp(self) -> None:
        """Start with an isolated Home Assistant instance and a mocked API."""
        config_dir = self.enterContext(TemporaryDirectory())
        hass = HomeAssistant(config_dir)
        self.api = create_autospec(RemehaHomeAPI, instance=True, spec_set=True)
        self.coordinator = RemehaHomeUpdateCoordinator(hass, self.api)
        self.addAsyncCleanup(self.coordinator.async_shutdown)

    async def test_refresh_builds_device_and_zone_data(self) -> None:
        """Expose the appliance, both zones and the energy readings after polling."""
        self.api.async_get_dashboard.return_value = json.loads(
            (FIXTURES / "dashboard.json").read_text(encoding="utf-8")
        )
        self.api.async_get_appliance_technical_information.return_value = json.loads(
            (FIXTURES / "technical_information.json").read_text(encoding="utf-8")
        )
        self.api.async_get_consumption_data_for_today.return_value = json.loads(
            (FIXTURES / "consumption.json").read_text(encoding="utf-8")
        )

        await self.coordinator.async_refresh()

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
        self.assertEqual(
            self.coordinator.get_device_info("test-appliance")["model"], "Test Heat Pump"
        )
        self.assertEqual(
            self.coordinator.get_device_info("test-climate-zone")["model"], "Test Gateway"
        )
        self.assertEqual(
            self.coordinator.get_device_info("test-hot-water-zone")["via_device"],
            (DOMAIN, "test-appliance"),
        )

    async def test_unauthorized_refresh_reports_auth_failure(self) -> None:
        """Mark expired credentials as an authentication failure for Home Assistant."""
        url = URL("https://example.invalid/homes/dashboard")
        request = RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
        self.api.async_get_dashboard.side_effect = ClientResponseError(
            request, (), status=401
        )

        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, level="ERROR"):
            await self.coordinator.async_refresh()

        self.assertFalse(self.coordinator.last_update_success)
        self.assertIsInstance(self.coordinator.last_exception, ConfigEntryAuthFailed)
