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
from homeassistant.helpers.config_entry_oauth2_flow import OAuth2Session

from custom_components.remeha_home_hitmarten.api import (
    RemehaHomeAuthFailed,
    RemehaHomeInvalidToken,
    RemehaHomeOAuth2Implementation,
)
from custom_components.remeha_home_hitmarten.const import DOMAIN
from remeha_fixtures import (
    CLOUD_ERROR_MARKER,
    HomeAssistantTestCase,
    dashboard_unauthorized_error,
    load_fixture,
    mock_remeha_api,
)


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
        self.auth_fixture = load_fixture("config_flow.json")
        self.exchange_token.return_value = self.auth_fixture["initial_token"].copy()

    async def async_enter_auth_step(self, result: ConfigFlowResult) -> str:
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
        flow_id = await self.async_enter_auth_step(result)
        return await self.flow.async_configure(flow_id, self.auth_fixture["login"])

    async def test_sign_in_creates_and_loads_entry(self) -> None:
        """Successful sign-in saves the token and starts polling."""
        result = await self.async_sign_in()
        await self.hass.async_block_till_done()

        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        entry = result["result"]
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [entry])
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(entry.title, "Remeha Home")
        self.assertEqual(entry.minor_version, 2)
        self.assertEqual(entry.data["auth_implementation"], DOMAIN)
        initial_token = self.auth_fixture["initial_token"]
        self.assertEqual(entry.data["token"]["access_token"], initial_token["access_token"])
        self.assertNotIn(CONF_PASSWORD, entry.data)
        self.exchange_token.assert_awaited_once_with(ANY, self.auth_fixture["login"])
        self.api.async_get_dashboard.assert_awaited_once_with()

    async def test_first_poll_failure_omits_email_from_setup_logs(self) -> None:
        """Keep the login email out of Home Assistant's setup warnings."""
        self.api.async_get_dashboard.side_effect = dashboard_unauthorized_error()

        with self.assertLogs(level="DEBUG") as logs:
            result = await self.async_sign_in()
            await self.hass.async_block_till_done()

        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        log_output = "\n".join(logs.output)
        self.assertIn("could not authenticate", log_output)
        self.assertNotIn(self.auth_fixture["login"][CONF_EMAIL], log_output)
        self.assertNotIn(CLOUD_ERROR_MARKER, log_output)

    async def test_sign_in_rejects_bad_credentials(self) -> None:
        """Rejected credentials return the auth form with an error."""
        self.exchange_token.side_effect = RemehaHomeAuthFailed
        result = await self.async_sign_in()

        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["step_id"], "auth")
        self.assertEqual(result["errors"], {"base": "failed_to_authenticate"})
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [])
        self.api_factory.assert_not_called()

    async def test_sign_in_rejects_invalid_token_without_logging_details(self) -> None:
        """Report an invalid token response without writing its contents."""
        self.exchange_token.side_effect = RemehaHomeInvalidToken("synthetic-oauth-token")
        with self.assertLogs(f"custom_components.{DOMAIN}", "ERROR") as logs:
            result = await self.async_sign_in()

        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "oauth_error")
        self.assertIn("Invalid OAuth token response", "\n".join(logs.output))
        self.assertNotIn("synthetic-oauth-token", "\n".join(logs.output))

    async def test_reauth_after_unauthorized_refresh_updates_entry(self) -> None:
        """A 401 starts reauth, which updates the existing entry and resumes polling."""
        result = await self.async_sign_in()
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        entry = result["result"]
        await self.hass.async_block_till_done()

        self.api.async_get_dashboard.side_effect = dashboard_unauthorized_error()
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        with self.assertLogs(f"custom_components.{DOMAIN}", "DEBUG") as logs:
            await coordinator.async_refresh()
            await self.hass.async_block_till_done()

        log_output = "\n".join(logs.output)
        self.assertIn("Starting reauthentication", log_output)
        for marker in (
            CLOUD_ERROR_MARKER,
            self.auth_fixture["login"][CONF_EMAIL],
            self.auth_fixture["login"][CONF_PASSWORD],
            self.auth_fixture["initial_token"]["access_token"],
        ):
            self.assertNotIn(marker, log_output)

        reauth_flows = self.flow.async_progress_by_handler(DOMAIN)
        self.assertEqual(len(reauth_flows), 1)
        reauth = reauth_flows[0]
        self.assertEqual(reauth["context"]["source"], SOURCE_REAUTH)
        self.assertEqual(reauth["context"]["entry_id"], entry.entry_id)
        reauth_id = reauth["flow_id"]
        self.assertEqual(self.flow.async_get(reauth_id)["step_id"], "reauth_confirm")

        replacement_token = self.auth_fixture["replacement_token"]
        self.exchange_token.return_value = replacement_token.copy()
        reloaded_api = mock_remeha_api()
        access_tokens_at_reload: list[str] = []

        def create_reloaded_api(session: OAuth2Session):
            access_tokens_at_reload.append(session.token["access_token"])
            return reloaded_api

        self.api_factory.side_effect = create_reloaded_api
        confirmed = await self.flow.async_configure(reauth_id, {})
        auth_id = await self.async_enter_auth_step(confirmed)
        result = await self.flow.async_configure(auth_id, self.auth_fixture["login"])
        await self.hass.async_block_till_done()

        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "reauth_successful")
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [entry])
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(entry.data["token"]["access_token"], replacement_token["access_token"])
        self.assertEqual(access_tokens_at_reload, [replacement_token["access_token"]])
        reloaded_api.async_get_dashboard.assert_awaited_once_with()
