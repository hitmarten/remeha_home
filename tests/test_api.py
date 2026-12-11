"""Verify that cloud request failures can be logged without sensitive data."""

from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, create_autospec

from aiohttp import ClientResponse, ClientResponseError, ClientSession, ServerTimeoutError
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.config_entry_oauth2_flow import OAuth2Session

from custom_components.remeha_home_hitmarten.api import (
    RemehaHomeAPI,
    RemehaHomeInvalidToken,
    RemehaHomeOAuth2Implementation,
)
from remeha_fixtures import CLOUD_ERROR_MARKER, cloud_response_error


class APIErrorTest(IsolatedAsyncioTestCase):
    """Keep sensitive identifiers and response bodies out of error reporting."""

    async def test_device_request_failure_preserves_only_http_status(self) -> None:
        """A failed write exposes its status without the device URL or message."""
        session = create_autospec(OAuth2Session, instance=True)
        response = MagicMock(spec=ClientResponse)
        response.raise_for_status.side_effect = cloud_response_error(500)
        session.async_request.return_value = response
        api = RemehaHomeAPI(session)

        with self.assertRaises(ClientResponseError) as raised:
            await api.async_set_off("synthetic-climate-zone")

        self.assertEqual(raised.exception.status, 500)
        self.assertNotIn(CLOUD_ERROR_MARKER, str(raised.exception))
        self.assertNotIn(CLOUD_ERROR_MARKER, repr(raised.exception))


class OAuthErrorTest(IsolatedAsyncioTestCase):
    """Exercise rejected token responses from a mocked HTTP session."""

    def setUp(self) -> None:
        """Create a session that returns a configurable OAuth response."""
        self.session = MagicMock(spec=ClientSession)
        self.response = MagicMock(spec=ClientResponse)
        self.response.json = AsyncMock()
        self.session.post.return_value.__aenter__.return_value = self.response
        self.oauth = RemehaHomeOAuth2Implementation(self.session)

    async def test_sign_in_timeout_keeps_timeout_classification(self) -> None:
        """Redact aiohttp timeout text while preserving Home Assistant's timeout path."""
        self.session.get = AsyncMock(side_effect=ServerTimeoutError(CLOUD_ERROR_MARKER))

        with self.assertRaisesRegex(TimeoutError, "^Cloud request timed out$"):
            await self.oauth.async_resolve_external_data(
                {"email": "synthetic@example.invalid", "password": "synthetic-password"}
            )

    async def test_oauth_rejection_logs_status_without_response_body(self) -> None:
        """Keep the existing reauthentication signal and log only the status."""
        self.response.status = 400
        self.response.json.return_value = {"error_description": "synthetic-oauth-error"}

        with (
            self.assertLogs(RemehaHomeOAuth2Implementation.__module__, "ERROR") as logs,
            self.assertRaises(ConfigEntryAuthFailed),
        ):
            await self.oauth.async_refresh_token({"refresh_token": "synthetic-refresh"})

        log_output = "\n".join(logs.output)
        self.assertIn("OAuth token request returned HTTP 400", log_output)
        self.assertNotIn("synthetic-oauth-error", log_output)
        self.assertNotIn("synthetic-refresh", log_output)
        self.response.json.assert_not_awaited()

    async def test_invalid_token_expiry_reports_safe_error(self) -> None:
        """A non-numeric expiry cannot leak the value in error text."""
        self.response.status = 200
        self.response.json.return_value = {"expires_in": "synthetic-token-detail"}

        with self.assertRaisesRegex(RemehaHomeInvalidToken, "^Invalid OAuth token response$"):
            await self.oauth.async_refresh_token({"refresh_token": "synthetic-refresh"})
