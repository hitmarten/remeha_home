"""Config flow for Remeha Home."""

from collections.abc import Mapping
from typing import Any
import logging

import aiohttp
import jwt
import voluptuous as vol

from homeassistant.config_entries import SOURCE_REAUTH, UnknownEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.data_entry_flow import UnknownFlow
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import AbstractOAuth2FlowHandler

from .const import DEFAULT_ENTRY_TITLE, DOMAIN
from .api import (
    RemehaHomeAuthFailed,
    RemehaHomeInvalidToken,
    RemehaHomeOAuth2Implementation,
)

_LOGGER = logging.getLogger(__name__)


def _account_subject(token: object) -> str | None:
    """Read the account subject from a token obtained from the Remeha API."""
    access_token = token.get("access_token") if isinstance(token, Mapping) else None
    if not isinstance(access_token, str):
        return None

    try:
        # Inspect the claim in the provider-issued token for account comparison only.
        claims = jwt.decode(access_token, options={"verify_signature": False})
    except (jwt.InvalidTokenError, UnicodeError):
        return None

    subject = claims.get("sub")
    return subject if isinstance(subject, str) and subject.strip() else None


class RemehaHomeLoginFlowHandler(AbstractOAuth2FlowHandler, domain=DOMAIN):
    """Config flow to handle RemehaHome authentication."""

    DOMAIN = DOMAIN
    MINOR_VERSION = 2

    def __init__(self):
        """Create a Remeha Home login flow."""
        super().__init__()
        self.flow_impl: RemehaHomeOAuth2Implementation = None  # type: ignore

    @property
    def logger(self) -> logging.Logger:
        """Return logger."""
        return _LOGGER

    async def async_step_reauth(self, user_input=None):
        """Perform reauth upon an API authentication error."""
        _LOGGER.debug("Starting reauthentication")
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        """Dialog that informs the user that reauth is required."""
        if user_input is None:
            return self.async_show_form(
                step_id="reauth_confirm",
                data_schema=vol.Schema({}),
                last_step=False,
            )
        return await self.async_step_user()

    async def async_step_user(self, user_input=None):
        """Handle a flow start."""
        if self.source != SOURCE_REAUTH:
            await self.async_set_unique_id(DOMAIN)

        # Create a new session with a cookie jar that does not quote cookies
        # This is necessary to avoid issues with the Remeha Home authentication flow
        cookie_jar = aiohttp.CookieJar(quote_cookie=False)

        self.async_register_implementation(
            self.hass,
            RemehaHomeOAuth2Implementation(
                async_create_clientsession(self.hass, cookie_jar=cookie_jar)
            ),
        )

        return await super().async_step_user(user_input)

    async def async_step_auth(self, user_input=None) -> dict[str, Any]:
        """Create an entry for auth."""
        errors = {}

        if user_input and CONF_EMAIL in user_input and CONF_PASSWORD in user_input:
            self.external_data = {
                "email": user_input[CONF_EMAIL],
                "password": user_input[CONF_PASSWORD],
            }
            try:
                return await self.async_step_creation()
            except RemehaHomeAuthFailed:
                errors["base"] = "failed_to_authenticate"
            except RemehaHomeInvalidToken:
                _LOGGER.error("Invalid OAuth token response")
                return self.async_abort(reason="oauth_error")

        if user_input is None or errors:
            return self.async_show_form(
                step_id="auth",
                data_schema=vol.Schema(
                    {
                        vol.Required(CONF_EMAIL, default=""): str,
                        vol.Required(CONF_PASSWORD, default=""): str,
                    }
                ),
                last_step=False,
                errors=errors,
            )

        return self.async_abort(reason="failed_to_authenticate")

    async def async_oauth_create_entry(self, data: dict) -> dict:
        """Create an oauth config entry or update existing entry for reauth."""
        if self.source == SOURCE_REAUTH:
            try:
                entry = self._get_reauth_entry()
            except UnknownEntry:
                # Home Assistant closes the reauth flow when the entry is removed.
                raise UnknownFlow from None
            subject = _account_subject(entry.data.get("token"))
            if subject is not None and _account_subject(data["token"]) != subject:
                return self.async_abort(reason="wrong_account")
            return self.async_update_reload_and_abort(entry, data_updates=data)

        return self.async_create_entry(title=DEFAULT_ENTRY_TITLE, data=data)
