"""Offline Home Assistant setup and synthetic Remeha responses."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import create_autospec, patch

from aiohttp import ClientResponseError, RequestInfo
from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.remeha_home_hitmarten.api import RemehaHomeAPI
from custom_components.remeha_home_hitmarten.const import DOMAIN

FIXTURES = Path(__file__).with_name("fixtures")
CLOUD_ERROR_MARKER = "synthetic-cloud-detail"


class HomeAssistantTestCase(IsolatedAsyncioTestCase):
    """Boot Home Assistant with the integration's cloud requests mocked."""

    async def asyncSetUp(self) -> None:
        """Start Home Assistant with a temporary config directory and a fresh client."""
        config_dir = self.enterContext(TemporaryDirectory())
        self.hass = HomeAssistant(config_dir)
        self.addAsyncCleanup(self.hass.async_stop, force=True)
        self.hass.config.skip_pip = True
        loader.async_setup(self.hass)
        self.assertIs(await bootstrap.async_from_config_dict({}, self.hass), self.hass)

        # OAuth's HTTP session is unused, and the test container has no multicast network.
        self.enterContext(
            patch(f"custom_components.{DOMAIN}.async_get_clientsession", autospec=True)
        )
        self.api = mock_remeha_api()
        self.api_factory = self.enterContext(
            patch(f"custom_components.{DOMAIN}.RemehaHomeAPI", return_value=self.api)
        )


def mock_remeha_api():
    """Return a fresh mocked client with the responses for one appliance."""
    api = create_autospec(RemehaHomeAPI, instance=True, spec_set=True)
    api.async_get_dashboard.return_value = load_fixture("dashboard.json")
    api.async_get_appliance_technical_information.return_value = load_fixture(
        "technical_information.json"
    )
    api.async_get_consumption_data_for_today.return_value = load_fixture("consumption.json")
    return api


def load_fixture(filename: str) -> dict:
    """Read a fresh copy of the synthetic data in a JSON fixture."""
    return json.loads((FIXTURES / filename).read_text(encoding="utf-8"))


def dashboard_unauthorized_error() -> ClientResponseError:
    """Simulate a dashboard request rejected because credentials have expired."""
    return cloud_response_error(401)


def cloud_response_error(status: int) -> ClientResponseError:
    """Simulate an HTTP error with a synthetic marker in its message and URL."""
    url = URL(f"https://example.invalid/appliances/{CLOUD_ERROR_MARKER}")
    request = RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url)
    return ClientResponseError(request, (), status=status, message=CLOUD_ERROR_MARKER)
