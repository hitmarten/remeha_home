"""Exercise Remeha sign-in and reauthentication through Home Assistant."""

from unittest.mock import ANY, patch

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResultType

from custom_components.remeha_home_hitmarten.api import (
    RemehaHomeAuthFailed,
    RemehaHomeOAuth2Implementation,
)
from custom_components.remeha_home_hitmarten.const import DOMAIN
from custom_components.remeha_home_hitmarten.coordinator import RemehaHomeUpdateCoordinator
from remeha_fixtures import (
    HomeAssistantTestCase,
    dashboard_unauthorized_error,
    mock_remeha_api,
)

LOGIN = {CONF_EMAIL: "test@example.invalid", CONF_PASSWORD: "synthetic-password"}


class ConfigFlowTest(HomeAssistantTestCase):
    """Use Home Assistant's flow manager with a mocked OAuth token exchange."""

    async def asyncSetUp(self) -> None:
        """Keep the config flow offline while exercising its real steps."""
        await super().asyncSetUp()
        self.flow = self.hass.config_entries.flow
        self.enterContext(
            patch(
                f"custom_components.{DOMAIN}.config_flow.async_create_clientsession",
                autospec=True,
            )
        )
        self.exchange_token = self.enterContext(
            patch.object(
                RemehaHomeOAuth2Implementation, "async_resolve_external_data", autospec=True
            )
        )
        self.exchange_token.return_value = {
            "access_token": "synthetic-initial-token",
            "expires_in": 3600,
        }

    async def async_get_auth_flow_id(self, result: ConfigFlowResult) -> str:
        """Select the Remeha implementation if Home Assistant asks for it."""
        self.assertEqual(result["type"], FlowResultType.FORM)
        if result["step_id"] == "pick_implementation":
            result = await self.flow.async_configure(
                result["flow_id"], {"implementation": DOMAIN}
            )
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["step_id"], "auth")
        return result["flow_id"]

    async def async_sign_in(self) -> ConfigFlowResult:
        """Start a user flow and submit the synthetic account details."""
        result = await self.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
        flow_id = await self.async_get_auth_flow_id(result)
        return await self.flow.async_configure(flow_id, LOGIN)

    async def test_sign_in_creates_and_loads_entry(self) -> None:
        """Successful sign-in saves the token and starts polling."""
        result = await self.async_sign_in()
        await self.hass.async_block_till_done()

        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        entry = result["result"]
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [entry])
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(entry.title, LOGIN[CONF_EMAIL])
        self.assertEqual(entry.data["auth_implementation"], DOMAIN)
        self.assertEqual(entry.data["token"]["access_token"], "synthetic-initial-token")
        self.assertNotIn(CONF_PASSWORD, entry.data)
        self.exchange_token.assert_awaited_once_with(ANY, LOGIN)
        self.api.async_get_dashboard.assert_awaited_once_with()

    async def test_sign_in_rejects_bad_credentials(self) -> None:
        """Rejected credentials return the auth form with an error."""
        self.exchange_token.side_effect = RemehaHomeAuthFailed
        result = await self.async_sign_in()

        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["step_id"], "auth")
        self.assertEqual(result["errors"], {"base": "failed_to_authenticate"})
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [])
        self.api_factory.assert_not_called()

    async def test_reauth_after_unauthorized_refresh_updates_entry(self) -> None:
        """A 401 starts reauth, which updates the existing entry and resumes polling."""
        result = await self.async_sign_in()
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        entry = result["result"]
        await self.hass.async_block_till_done()

        self.api.async_get_dashboard.side_effect = dashboard_unauthorized_error()
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        with self.assertLogs(RemehaHomeUpdateCoordinator.__module__, level="ERROR"):
            await coordinator.async_refresh()
        await self.hass.async_block_till_done()

        reauth_flows = self.flow.async_progress_by_handler(DOMAIN)
        self.assertEqual(len(reauth_flows), 1)
        reauth = reauth_flows[0]
        self.assertEqual(reauth["context"]["source"], SOURCE_REAUTH)
        self.assertEqual(reauth["context"]["entry_id"], entry.entry_id)
        reauth_id = reauth["flow_id"]
        self.assertEqual(self.flow.async_get(reauth_id)["step_id"], "reauth_confirm")

        self.exchange_token.return_value = {
            "access_token": "synthetic-replacement-token",
            "expires_in": 3600,
        }
        reloaded_api = mock_remeha_api()
        self.api_factory.return_value = reloaded_api
        confirmed = await self.flow.async_configure(reauth_id, {})
        auth_id = await self.async_get_auth_flow_id(confirmed)
        result = await self.flow.async_configure(auth_id, LOGIN)
        await self.hass.async_block_till_done()

        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "reauth_successful")
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [entry])
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(entry.data["token"]["access_token"], "synthetic-replacement-token")
        reloaded_api.async_get_dashboard.assert_awaited_once_with()
