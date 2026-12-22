"""Verify that cloud request failures can be logged without sensitive data."""

import asyncio
from datetime import date, datetime, timedelta, timezone
from http.cookies import SimpleCookie
import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, MagicMock, create_autospec, patch

from aiohttp import (
    ClientConnectionError,
    ClientResponse,
    ClientResponseError,
    ClientSession,
    ContentTypeError,
    ServerTimeoutError,
)
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.config_entry_oauth2_flow import OAuth2Session

from custom_components.remeha_home_hitmarten.api import (
    OAUTH_HOST,
    RemehaHomeAPI,
    RemehaHomeInvalidToken,
    RemehaHomeOAuth2Implementation,
)
from remeha_fixtures import CLOUD_ERROR_MARKER, cloud_response_error, load_fixture


class ScheduleRequestTest(IsolatedAsyncioTestCase):
    """Check the read-only clock program endpoints."""

    async def test_paths(self) -> None:
        """Request the program by zone and number."""
        api = RemehaHomeAPI()
        for read, args, path in (
            (
                api.async_get_heating_time_program,
                ("test-climate-zone", 2),
                "/climate-zones/test-climate-zone/time-programs/heating/2",
            ),
            (
                api.async_get_activities,
                ("test-climate-zone",),
                "/climate-zones/test-climate-zone/activities",
            ),
            (
                api.async_get_hot_water_time_program,
                ("test-hot-water-zone", 3),
                "/hot-water-zones/test-hot-water-zone/time-programs/3",
            ),
            (
                api.async_get_heating_curve,
                ("test-climate-zone",),
                "/climate-zones/test-climate-zone/heating-curve",
            ),
        ):
            with self.subTest(path=path), patch.object(api, "_async_get_json") as request:
                await read(*args)
                request.assert_awaited_once_with(path)


class DailyConsumptionTest(IsolatedAsyncioTestCase):
    """Check the calendar dates sent to the daily energy endpoint."""

    async def test_requested_day(self) -> None:
        """Request the entire selected calendar day even when it differs from today."""
        api = RemehaHomeAPI()
        with patch.object(api, "_async_get_json") as read:
            await api.async_get_daily_consumption("test-appliance", date(2026, 3, 29))
        read.assert_awaited_once_with(
            "/appliances/test-appliance/energyconsumption/daily"
            "?startDate=2026-03-29 00:00:00.000000Z&endDate=2026-03-29 23:59:59.000000Z"
        )

    async def test_requested_range(self) -> None:
        """Request the full inclusive calendar range across multiple days."""
        api = RemehaHomeAPI()
        with patch.object(api, "_async_get_json") as read:
            await api.async_get_daily_consumption_range(
                "test-appliance", date(2026, 1, 1), date(2026, 1, 31)
            )
        read.assert_awaited_once_with(
            "/appliances/test-appliance/energyconsumption/daily"
            "?startDate=2026-01-01 00:00:00.000000Z&endDate=2026-01-31 23:59:59.000000Z"
        )


class TemporaryOverrideTest(IsolatedAsyncioTestCase):
    """Check the payload that ends an override on the appliance."""

    async def test_end_time(self) -> None:
        """Send timed ends in UTC and omit the field for schedule-based overrides."""
        local_end = datetime(2026, 3, 29, 0, 30, 15, 999999, timezone(timedelta(hours=1)))
        for args, expected in (
            ((), {"roomTemperatureSetPoint": 21.5}),
            (
                (local_end,),
                {"roomTemperatureSetPoint": 21.5, "endTime": "2026-03-28T23:30:15Z"},
            ),
        ):
            api = RemehaHomeAPI()
            with self.subTest(args=args), patch.object(api, "_async_api_request") as request:
                await api.async_set_temporary_override("test-climate-zone", 21.5, *args)
                request.assert_awaited_once_with(
                    "POST",
                    "/climate-zones/test-climate-zone/modes/temporary-override",
                    json=expected,
                )


class ConfigurationWriteTest(IsolatedAsyncioTestCase):
    """Check the write endpoints for heating curves, activities, and preheat."""

    async def test_payloads(self) -> None:
        """Use the exact HTTP methods, paths, and JSON bodies expected by Remeha."""
        api = RemehaHomeAPI()
        with patch.object(api, "_async_api_request") as request:
            await api.async_set_heating_curve("test-climate-zone", 1.4, 21.5)
            request.assert_awaited_once_with(
                "POST",
                "/climate-zones/test-climate-zone/heating-curve",
                json={"slope": 1.4, "baseSetpoint": 21.5},
            )
        with patch.object(api, "_async_api_request") as request:
            payload = [{"activityNumber": 1, "temperature": 21.0}]
            await api.async_set_heating_activities("test-climate-zone", payload)
            request.assert_awaited_once_with(
                "PUT",
                "/climate-zones/test-climate-zone/activities/heating",
                json=payload,
            )
        with patch.object(api, "_async_api_request") as request:
            await api.async_set_pre_heat(
                "test-appliance", {"zone-1": False, "zone-2": True}
            )
            request.assert_awaited_once_with(
                "POST",
                "/appliances/test-appliance/preheat",
                json={
                    "climateZones": [
                        {"climateZoneId": "zone-1", "preHeatEnabled": False},
                        {"climateZoneId": "zone-2", "preHeatEnabled": True},
                    ]
                },
            )
        with patch.object(api, "_async_api_request") as request:
            await api.async_set_holiday_schedule(
                "test-appliance", date(2026, 7, 1), date(2026, 7, 10)
            )
            request.assert_awaited_once_with(
                "POST",
                "/appliances/test-appliance/holidayschedule",
                json={
                    "holidayModeStartTime": "2026-07-01T00:00:00Z",
                    "holidayModeEndTime": "2026-07-10T00:00:00Z",
                },
            )
        with patch.object(api, "_async_api_request") as request:
            await api.async_cancel_holiday_schedule("test-appliance")
            request.assert_awaited_once_with(
                "POST",
                "/appliances/test-appliance/holidayschedule",
                json={
                    "holidayModeStartTime": "0001-01-01T00:00:00Z",
                    "holidayModeEndTime": "0001-01-01T00:00:01Z",
                },
            )


class APIErrorTest(IsolatedAsyncioTestCase):
    """Keep sensitive identifiers and response bodies out of error reporting."""

    async def test_read_deadlines_include_response_body(self) -> None:
        """Expire each read's 30-second budget while decoding its response."""
        session = create_autospec(OAuth2Session, instance=True)
        response = MagicMock(spec=ClientResponse)

        async def read_body():
            await asyncio.sleep(0)

        session.async_request.return_value = response
        api = RemehaHomeAPI(session)
        for read, args in (
            (api.async_get_dashboard, ()),
            (api.async_get_appliance_technical_information, ("test-appliance",)),
            (api.async_get_daily_consumption, ("test-appliance", date(2026, 1, 2))),
            (
                api.async_get_daily_consumption_range,
                ("test-appliance", date(2026, 1, 1), date(2026, 1, 3)),
            ),
            (api.async_get_activities, ("test-climate-zone",)),
            (api.async_get_heating_time_program, ("test-climate-zone", 1)),
            (api.async_get_hot_water_time_program, ("test-hot-water-zone", 1)),
            (api.async_get_heating_curve, ("test-climate-zone",)),
        ):
            with self.subTest(read=read.__name__):
                response.json = AsyncMock(side_effect=read_body)
                with (
                    patch("asyncio.timeout", return_value=asyncio.timeout(0)) as timeout,
                    self.assertRaises(TimeoutError),
                ):
                    await read(*args)
                timeout.assert_called_once_with(30)
                response.json.assert_awaited_once()

    async def test_connection_error_preserves_classification(self) -> None:
        """Expose a connection failure to the coordinator without any raw details."""
        session = create_autospec(OAuth2Session, instance=True)
        session.async_request.side_effect = ClientConnectionError(CLOUD_ERROR_MARKER)
        with self.assertRaises(ClientConnectionError) as raised:
            await RemehaHomeAPI(session).async_get_dashboard()
        self.assertNotIn(CLOUD_ERROR_MARKER, str(raised.exception))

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


class OAuthTest(IsolatedAsyncioTestCase):
    """Exercise OAuth requests and token responses from a mocked HTTP session."""

    def setUp(self) -> None:
        """Create a session that returns a configurable OAuth response."""
        self.session = MagicMock(spec=ClientSession)
        self.response = MagicMock(spec=ClientResponse)
        self.response.json = AsyncMock()
        self.session.post.return_value.__aenter__.return_value = self.response
        self.oauth = RemehaHomeOAuth2Implementation(self.session)

    async def test_sign_in_sends_authorization_code_as_a_string(self) -> None:
        """Send the decoded callback code as one form field in the token request."""
        fixture = load_fixture("config_flow.json")
        oauth = fixture["oauth"]
        cookies = SimpleCookie()
        cookies["x-ms-cpim-csrf"] = oauth["csrf_cookie"]
        cookies["x-ms-cpim-csrf"]["domain"] = OAUTH_HOST
        self.session.cookie_jar = cookies.values()
        authorize = MagicMock(spec=ClientResponse, headers=oauth["authorize_headers"])
        callback = MagicMock(spec=ClientResponse, headers=oauth["callback_headers"])
        self.session.get = AsyncMock(side_effect=(authorize, callback))
        login = MagicMock(
            spec=ClientResponse,
            text=AsyncMock(return_value=json.dumps(oauth["sign_in_response"])),
        )
        self.session.post.side_effect = (
            AsyncMock(return_value=login)(),
            self.session.post.return_value,
        )
        self.response.status = 200
        self.response.json.return_value = fixture["initial_token"].copy()

        token = await self.oauth.async_resolve_external_data(fixture["login"])

        self.assertEqual(self.session.post.call_count, 2)
        grant = self.session.post.call_args.kwargs["data"]
        self.assertEqual(grant["grant_type"], "authorization_code")
        self.assertEqual(grant["code"], oauth["authorization_code"])
        self.assertEqual(token, fixture["initial_token"])

    async def test_sign_in_timeout_keeps_timeout_classification(self) -> None:
        """Redact aiohttp timeout text while preserving Home Assistant's timeout path."""
        self.session.get = AsyncMock(side_effect=ServerTimeoutError(CLOUD_ERROR_MARKER))

        with self.assertRaisesRegex(TimeoutError, "^Cloud request timed out$"):
            await self.oauth.async_resolve_external_data(
                {"email": "synthetic@example.invalid", "password": "synthetic-password"}
            )

    async def test_oauth_rejection_logs_status_without_response_body(self) -> None:
        """Keep the existing reauthentication signal and log only the status."""
        oauth = load_fixture("config_flow.json")["oauth"]
        error = oauth["refresh_error"]
        self.response.status = 400
        for body_description, payload, json_error in (
            ("JSON with description", error, None),
            ("JSON without description", {"error": error["error"]}, None),
            ("HTML", None, ContentTypeError(self.response.request_info, ())),
        ):
            with self.subTest(body=body_description):
                self.response.json.return_value = payload
                self.response.json.side_effect = json_error
                with (
                    self.assertLogs(RemehaHomeOAuth2Implementation.__module__, "ERROR") as logs,
                    self.assertRaises(ConfigEntryAuthFailed),
                ):
                    await self.oauth.async_refresh_token({"refresh_token": oauth["refresh_token"]})

                log_output = "\n".join(logs.output)
                self.assertIn("OAuth token request returned HTTP 400", log_output)
                self.assertNotIn(error["error_description"], log_output)
                self.assertNotIn(oauth["refresh_token"], log_output)
                self.response.json.assert_not_awaited()

    async def test_invalid_token_expiry_reports_safe_error(self) -> None:
        """A non-numeric expiry cannot leak the value in error text."""
        self.response.status = 200
        self.response.json.return_value = {"expires_in": "synthetic-token-detail"}

        with self.assertRaisesRegex(RemehaHomeInvalidToken, "^Invalid OAuth token response$"):
            await self.oauth.async_refresh_token({"refresh_token": "synthetic-refresh"})
