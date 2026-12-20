"""Offline Home Assistant setup and synthetic Remeha responses."""

from inspect import signature
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest import IsolatedAsyncioTestCase
from unittest.mock import create_autospec, patch

from aiohttp import ClientResponseError, RequestInfo
from homeassistant import bootstrap, loader
from homeassistant.config_entries import SOURCE_USER, ConfigEntry, ConfigEntryDisabler
from homeassistant.core import HomeAssistant
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from custom_components.remeha_home_hitmarten.api import RemehaHomeAPI
from custom_components.remeha_home_hitmarten.const import DOMAIN

FIXTURES = Path(__file__).with_name("fixtures")
CLOUD_ERROR_MARKER = "synthetic-cloud-detail"


def make_config_entry(
    title: str,
    *,
    minor_version: int,
    unique_id: str | None = DOMAIN,
    disabled_by: ConfigEntryDisabler | None = None,
) -> ConfigEntry:
    """Create an entry with synthetic credentials for either supported version."""
    entry_kwargs = {}
    if "subentries_data" in signature(ConfigEntry).parameters:
        entry_kwargs["subentries_data"] = None
    return ConfigEntry(
        domain=DOMAIN,
        title=title,
        data={
            "auth_implementation": DOMAIN,
            "token": load_fixture("config_flow.json")["initial_token"],
        },
        options={},
        source=SOURCE_USER,
        unique_id=unique_id,
        version=1,
        minor_version=minor_version,
        disabled_by=disabled_by,
        discovery_keys=MappingProxyType({}),
        **entry_kwargs,
    )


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
    api.async_get_daily_consumption.return_value = load_fixture("consumption.json")
    schedules = load_fixture("schedules.json")
    api.async_get_heating_time_program.return_value = schedules["heating"]
    api.async_get_activities.return_value = schedules["activities"]
    api.async_get_hot_water_time_program.return_value = schedules["hot_water"]
    api.async_get_heating_curve.side_effect = cloud_response_error(404)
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
