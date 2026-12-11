"""Exercise Remeha sign-in and reauthentication through Home Assistant."""

from copy import deepcopy
from unittest.mock import ANY, patch

import jwt

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_USER,
    ConfigEntry,
    ConfigEntryDisabler,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.data_entry_flow import FlowResultType, UnknownFlow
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
    make_config_entry,
    mock_remeha_api,
)


class ConfigFlowTest(HomeAssistantTestCase):
    """Use Home Assistant's flow manager with a mocked OAuth token exchange."""

    async def asyncSetUp(self) -> None:
        """Keep the config flow offline while exercising its real steps."""
        await super().asyncSetUp()
        self.flow = self.hass.config_entries.flow
        self.create_session = self.enterContext(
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

    async def async_submit_reauth(self, entry: ConfigEntry) -> ConfigFlowResult:
        """Start reauthentication for an entry and submit the synthetic login."""
        result = await self.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
            data=entry.data,
        )
        self.assertEqual(result["step_id"], "reauth_confirm")
        return await self.async_complete_reauth(result["flow_id"])

    async def async_complete_reauth(self, reauth_id: str) -> ConfigFlowResult:
        """Confirm an existing reauthentication flow and submit the synthetic login."""
        confirmed = await self.flow.async_configure(reauth_id, {})
        flow_id = await self.async_enter_auth_step(confirmed)
        return await self.flow.async_configure(flow_id, self.auth_fixture["login"])

    def account_token(self, fixture_key: str, subject: str | None) -> dict:
        """Build a synthetic JWT with the given subject and a fixture-specific ID."""
        token = self.auth_fixture[fixture_key].copy()
        claims = {"jti": token["access_token"]}
        if subject is not None:
            claims["sub"] = subject
        token["access_token"] = jwt.encode(claims, key="", algorithm="none")
        return token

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

    async def test_duplicate_setup_aborts_before_sign_in(self) -> None:
        """A configured entry blocks setup even if it has no unique ID."""
        result = await self.async_sign_in()
        entry = result["result"]
        await self.hass.async_block_till_done()
        stored_data = deepcopy(dict(entry.data))
        self.create_session.reset_mock()
        self.exchange_token.reset_mock()
        self.api_factory.reset_mock()

        for unique_id in (DOMAIN, None):
            with self.subTest(unique_id=unique_id):
                self.hass.config_entries.async_update_entry(entry, unique_id=unique_id)
                result = await self.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
                self.assertEqual(result["type"], FlowResultType.ABORT)
                self.assertEqual(result["reason"], "single_instance_allowed")

        await self.hass.async_block_till_done()
        self.assertEqual(entry.data, stored_data)
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [entry])
        self.create_session.assert_not_called()
        self.exchange_token.assert_not_awaited()
        self.api_factory.assert_not_called()

    async def test_reauth_rejects_different_or_missing_subject(self) -> None:
        """An identified account requires a matching replacement subject."""
        self.exchange_token.return_value = self.account_token(
            "initial_token", self.auth_fixture["account_subject"]
        )
        result = await self.async_sign_in()
        entry = result["result"]
        await self.hass.async_block_till_done()
        stored_data = deepcopy(dict(entry.data))
        self.api_factory.reset_mock()

        for subject in (self.auth_fixture["different_account_subject"], None, " "):
            with self.subTest(subject=subject):
                self.exchange_token.return_value = self.account_token("replacement_token", subject)
                result = await self.async_submit_reauth(entry)
                await self.hass.async_block_till_done()

                self.assertEqual(result["type"], FlowResultType.ABORT)
                self.assertEqual(result["reason"], "wrong_account")
                self.assertEqual(entry.data, stored_data)
                self.api_factory.assert_not_called()

    async def test_reauth_updates_legacy_entry_without_subject_or_unique_id(self) -> None:
        """Successful sign-in can recover an older entry with an opaque token."""
        other_entry = make_config_entry(
            "Other Remeha Home entry", minor_version=2, disabled_by=ConfigEntryDisabler.USER
        )
        entry = make_config_entry("Remeha Home", minor_version=2, unique_id=None)
        await self.hass.config_entries.async_add(other_entry)
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()
        other_data = deepcopy(dict(other_entry.data))
        self.api_factory.reset_mock()
        replacement = self.account_token("replacement_token", self.auth_fixture["account_subject"])
        self.exchange_token.return_value = replacement.copy()

        result = await self.async_submit_reauth(entry)
        await self.hass.async_block_till_done()

        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "reauth_successful")
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [other_entry, entry])
        self.assertEqual(other_entry.data, other_data)
        self.assertEqual(entry.data["token"]["access_token"], replacement["access_token"])
        self.api_factory.assert_called_once()
        reloaded_session = self.api_factory.call_args.args[0]
        self.assertEqual(reloaded_session.config_entry.entry_id, entry.entry_id)

    async def test_removing_entry_during_reauth_closes_flow(self) -> None:
        """A pending sign-in cannot update or recreate a removed entry."""
        result = await self.async_sign_in()
        entry = result["result"]
        await self.hass.async_block_till_done()
        self.api_factory.reset_mock()

        async def remove_entry(*_args):
            await self.hass.config_entries.async_remove(entry.entry_id)
            return self.auth_fixture["replacement_token"].copy()

        self.exchange_token.side_effect = remove_entry
        with self.assertRaises(UnknownFlow):
            await self.async_submit_reauth(entry)

        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [])
        self.api_factory.assert_not_called()

    async def test_reauth_after_unauthorized_refresh_updates_entry(self) -> None:
        """A 401 starts reauth, which updates the existing entry and resumes polling."""
        subject = self.auth_fixture["account_subject"]
        initial_token = self.account_token("initial_token", subject)
        self.exchange_token.return_value = initial_token.copy()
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
            initial_token["access_token"],
        ):
            self.assertNotIn(marker, log_output)

        reauth_flows = self.flow.async_progress_by_handler(DOMAIN)
        self.assertEqual(len(reauth_flows), 1)
        reauth = reauth_flows[0]
        self.assertEqual(reauth["context"]["source"], SOURCE_REAUTH)
        self.assertEqual(reauth["context"]["entry_id"], entry.entry_id)
        reauth_id = reauth["flow_id"]
        self.assertEqual(self.flow.async_get(reauth_id)["step_id"], "reauth_confirm")

        replacement_token = self.account_token("replacement_token", subject)
        self.exchange_token.return_value = replacement_token.copy()
        reloaded_api = mock_remeha_api()
        access_tokens_at_reload: list[str] = []

        def create_reloaded_api(session: OAuth2Session):
            access_tokens_at_reload.append(session.token["access_token"])
            return reloaded_api

        self.api_factory.side_effect = create_reloaded_api
        result = await self.async_complete_reauth(reauth_id)
        await self.hass.async_block_till_done()

        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "reauth_successful")
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [entry])
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        self.assertEqual(entry.data["token"]["access_token"], replacement_token["access_token"])
        self.assertEqual(access_tokens_at_reload, [replacement_token["access_token"]])
        reloaded_api.async_get_dashboard.assert_awaited_once_with()
