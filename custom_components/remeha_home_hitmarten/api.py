"""API for Remeha Home bound to Home Assistant OAuth."""

import base64
from contextlib import contextmanager
import datetime
import hashlib
import json
import logging
import secrets
import urllib.parse

import asyncio
from aiohttp import ClientConnectionError, ClientError, ClientResponseError, ClientSession, RequestInfo
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from homeassistant.helpers.config_entry_oauth2_flow import (
    AbstractOAuth2Implementation,
    OAuth2Session,
)
from homeassistant.exceptions import ConfigEntryAuthFailed

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

API_ORIGIN = "https://api.bdrthermea.net"
OAUTH_HOST = "remehalogin.bdrthermea.net"
OAUTH_ORIGIN = f"https://{OAUTH_HOST}"

HOLIDAY_START_KEY = "holidayModeStartTime"
HOLIDAY_END_KEY = "holidayModeEndTime"
# Remeha has no separate cancel endpoint and enforces start < end.
HOLIDAY_CANCEL_BODY = {
    HOLIDAY_START_KEY: "0001-01-01T00:00:00Z",
    HOLIDAY_END_KEY: "0001-01-01T00:00:01Z",
}


@contextmanager
def _safe_request_errors(origin: str):
    """Keep HTTP status available without exposing request or response details."""
    try:
        yield
    except ClientResponseError as err:
        url = URL(origin)
        request = RequestInfo(
            url, err.request_info.method, CIMultiDictProxy(CIMultiDict()), url
        )
        raise ClientResponseError(request, (), status=err.status) from None
    except TimeoutError:
        raise TimeoutError("Cloud request timed out") from None
    except ClientConnectionError:
        raise ClientConnectionError("Cloud connection failed") from None
    except ClientError:
        raise ClientError("Cloud request failed") from None


class RemehaHomeAPI:
    """Provide Remeha Home authentication tied to an OAuth2 based config entry."""

    def __init__(
        self,
        oauth_session: OAuth2Session = None,
    ) -> None:
        """Initialize Remeha Home auth."""
        self._oauth_session = oauth_session

    async def async_get_access_token(self) -> str:
        """Return a valid access token."""
        if not self._oauth_session.valid_token:
            await self._oauth_session.async_ensure_token_valid()

        return self._oauth_session.token["access_token"]

    async def _async_api_request(self, method: str, path: str, **kwargs):
        headers = kwargs.pop("headers", {})
        with _safe_request_errors(API_ORIGIN):
            response = await self._oauth_session.async_request(
                method,
                f"{API_ORIGIN}/Mobile/api{path}",
                **kwargs,
                headers={
                    **headers,
                    "Ocp-Apim-Subscription-Key": "df605c5470d846fc91e848b1cc653ddf",
                },
            )
            response.raise_for_status()
            return response

    async def _async_get_json(self, path: str) -> dict | list[dict]:
        """Bound each read, including OAuth refresh and the response body."""
        async with asyncio.timeout(30):
            response = await self._async_api_request("GET", path)
            return await response.json()

    async def async_get_dashboard(self) -> dict:
        """Return the Remeha Home dashboard JSON."""
        # Add a timestamp to the request to prevent caching
        timestamp = int(datetime.datetime.now().timestamp())
        return await self._async_get_json(f"/homes/dashboard?t={timestamp}")

    async def async_set_manual(self, climate_zone_id: str, setpoint: float):
        """Set a climate zone to manual mode with a specific temperature setpoint."""
        await self._async_api_request(
            "POST",
            f"/climate-zones/{climate_zone_id}/modes/manual",
            json={
                "roomTemperatureSetPoint": setpoint,
            },
        )

    async def async_set_schedule(self, climate_zone_id: str, heating_program_id: int):
        """Set a climate zone to schedule mode.

        The supplied heating program id should match the current heating program id.
        """
        await self._async_api_request(
            "POST",
            f"/climate-zones/{climate_zone_id}/modes/schedule",
            json={
                "heatingProgramId": heating_program_id,
            },
        )

    async def async_set_temporary_override(
        self,
        climate_zone_id: str,
        setpoint: float,
        end_time: datetime.datetime | None = None,
    ):
        """Override the schedule until an aware end time or the next transition."""
        payload = {"roomTemperatureSetPoint": setpoint}
        if end_time is not None:
            utc_end = end_time.astimezone(datetime.UTC)
            payload["endTime"] = utc_end.strftime("%Y-%m-%dT%H:%M:%SZ")
        await self._async_api_request(
            "POST",
            f"/climate-zones/{climate_zone_id}/modes/temporary-override",
            json=payload,
        )

    async def async_set_off(self, climate_zone_id: str):
        """Set a climate zone to off."""
        await self._async_api_request(
            "POST",
            f"/climate-zones/{climate_zone_id}/modes/anti-frost",
        )

    async def async_activate_heating_time_program(
        self, climate_zone_id: str, time_program_id: int
    ):
        """Set a climate zone to schedule mode with a specific time program."""
        await self._async_api_request(
            "POST",
            f"/climate-zones/{climate_zone_id}/time-programs/heating/{time_program_id}/activate",
        )

    async def async_get_heating_time_program(
        self, climate_zone_id: str, time_program_id: int
    ) -> dict:
        """Get the switching points of a heating program."""
        return await self._async_get_json(
            f"/climate-zones/{climate_zone_id}/time-programs/heating/{time_program_id}"
        )

    async def async_get_activities(self, climate_zone_id: str) -> list[dict]:
        """Get the names and temperatures of a climate zone's activities."""
        return await self._async_get_json(f"/climate-zones/{climate_zone_id}/activities")

    async def async_set_heating_activities(
        self, climate_zone_id: str, activities: list[dict]
    ) -> None:
        """Write all heating activity temperatures for a climate zone."""
        await self._async_api_request(
            "PUT",
            f"/climate-zones/{climate_zone_id}/activities/heating",
            json=activities,
        )

    async def async_get_heating_curve(self, climate_zone_id: str) -> dict:
        """Get the heating curve parameters and limits for a climate zone."""
        return await self._async_get_json(f"/climate-zones/{climate_zone_id}/heating-curve")

    async def async_set_heating_curve(
        self, climate_zone_id: str, slope: float, base_setpoint: float
    ) -> None:
        """Write both slope and base setpoint for a climate zone's heating curve."""
        await self._async_api_request(
            "POST",
            f"/climate-zones/{climate_zone_id}/heating-curve",
            json={"slope": slope, "baseSetpoint": base_setpoint},
        )

    async def async_set_pre_heat(
        self, appliance_id: str, enabled_by_zone: dict[str, bool]
    ) -> None:
        """Write preheat settings for every climate zone on an appliance."""
        await self._async_api_request(
            "POST",
            f"/appliances/{appliance_id}/preheat",
            json={
                "climateZones": [
                    {"climateZoneId": zone_id, "preHeatEnabled": enabled}
                    for zone_id, enabled in enabled_by_zone.items()
                ]
            },
        )

    async def async_set_holiday_schedule(
        self, appliance_id: str, start_date: datetime.date, end_date: datetime.date
    ) -> None:
        """Schedule a whole-day holiday period (end_date is the return day)."""
        await self._async_api_request(
            "POST",
            f"/appliances/{appliance_id}/holidayschedule",
            json={
                HOLIDAY_START_KEY: f"{start_date.isoformat()}T00:00:00Z",
                HOLIDAY_END_KEY: f"{end_date.isoformat()}T00:00:00Z",
            },
        )

    async def async_cancel_holiday_schedule(self, appliance_id: str) -> None:
        """Cancel an active or scheduled holiday period."""
        await self._async_api_request(
            "POST",
            f"/appliances/{appliance_id}/holidayschedule",
            json=HOLIDAY_CANCEL_BODY,
        )

    async def async_get_hot_water_time_program(
        self, hot_water_zone_id: str, time_program_id: int
    ) -> dict:
        """Get the switching points of a hot water program."""
        return await self._async_get_json(
            f"/hot-water-zones/{hot_water_zone_id}/time-programs/{time_program_id}"
        )

    async def async_set_fireplace_mode(self, climate_zone_id: str, enabled: bool):
        """Set fireplace mode for a climate zone."""
        await self._async_api_request(
            "POST",
            f"/climate-zones/{climate_zone_id}/modes/fireplacemode",
            json={"fireplaceModeActive": enabled},
        )

    async def async_set_hot_water_mode(self, hot_water_zone_id: str, mode: str):
        """Set a hot water zone to the mode with this endpoint name."""
        await self._async_api_request(
            "POST", f"/hot-water-zones/{hot_water_zone_id}/modes/{mode}"
        )

    async def async_set_hot_water_setpoint(
        self, hot_water_zone_id: str, activity: str, setpoint: float
    ):
        """Set the temperature of the comfort or reduced (Eco) activity."""
        await self._async_api_request(
            "POST",
            f"/hot-water-zones/{hot_water_zone_id}/{activity}-setpoint",
            json={f"{activity}Setpoint": setpoint},
        )

    async def async_get_appliance_technical_information(
        self, appliance_id: str
    ) -> dict:
        """Get technical information for an appliance."""
        return await self._async_get_json(f"/appliances/{appliance_id}/technicaldetails")

    async def async_get_daily_consumption(self, appliance_id: str, day: datetime.date) -> dict:
        """Request the daily bucket for the selected Home Assistant calendar date."""
        return await self.async_get_daily_consumption_range(appliance_id, day, day)

    async def async_get_daily_consumption_range(
        self, appliance_id: str, start_date: datetime.date, end_date: datetime.date
    ) -> dict:
        """Request daily buckets across an inclusive calendar date range."""
        return await self._async_get_json(
            f"/appliances/{appliance_id}/energyconsumption/daily"
            f"?startDate={start_date} 00:00:00.000000Z&endDate={end_date} 23:59:59.000000Z"
        )


class RemehaHomeAuthFailed(Exception):
    """Error to indicate that authentication failed."""


class RemehaHomeInvalidToken(ValueError):
    """The token response could not be used by Home Assistant."""


class RemehaHomeOAuth2Implementation(AbstractOAuth2Implementation):
    """Custom OAuth2 implementation for the Remeha Home integration."""

    def __init__(self, session: ClientSession) -> None:
        """Create a Remeha Home OAuth2 implementation."""
        self._session = session

    @property
    def name(self) -> str:
        """Name of the implementation."""
        return "Remeha Home"

    @property
    def domain(self) -> str:
        """Domain that is providing the implementation."""
        return DOMAIN

    async def async_resolve_external_data(self, external_data) -> dict:
        """Resolve external data to tokens."""
        with _safe_request_errors(OAUTH_ORIGIN):
            return await self._async_sign_in(external_data)

    async def _async_sign_in(self, external_data) -> dict:
        email = external_data["email"]
        password = external_data["password"]

        # Generate a random state and code challenge
        random_state = secrets.token_urlsafe()
        code_challenge = secrets.token_urlsafe(64)
        code_challenge_sha256 = (
            base64.urlsafe_b64encode(
                hashlib.sha256(code_challenge.encode("ascii")).digest()
            )
            .decode("ascii")
            .rstrip("=")
        )

        async with asyncio.timeout(60):
            # Request the login page starting a new login transaction
            response = await self._session.get(
                f"{OAUTH_ORIGIN}/bdrb2cprod.onmicrosoft.com/oauth2/v2.0/authorize",
                params={
                    "response_type": "code",
                    "client_id": "6ce007c6-0628-419e-88f4-bee2e6418eec",
                    "redirect_uri": "com.b2c.remehaapp://login-callback",
                    "scope": "openid https://bdrb2cprod.onmicrosoft.com/iotdevice/user_impersonation offline_access",
                    "state": random_state,
                    "code_challenge": code_challenge_sha256,
                    "code_challenge_method": "S256",
                    "p": "B2C_1A_RPSignUpSignInNewRoomV3.1",
                    "brand": "remeha",
                    "lang": "en",
                    "nonce": "defaultNonce",
                    "prompt": "login",
                    "signUp": "False",
                },
            )
            response.raise_for_status()

            # Find the request id from the headers and package it up in base64 encoded json
            request_id = response.headers["x-request-id"]
            state_properties_json = f'{{"TID":"{request_id}"}}'.encode("ascii")
            state_properties = (
                base64.urlsafe_b64encode(state_properties_json)
                .decode("ascii")
                .rstrip("=")
            )

            # Find the CSRF token in the "x-ms-cpim-csrf" header
            csrf_token = next(
                cookie.value
                for cookie in self._session.cookie_jar
                if (
                    cookie.key == "x-ms-cpim-csrf"
                    and cookie["domain"] == OAUTH_HOST
                )
            )

            # Post the user credentials to authenticate
            response = await self._session.post(
                f"{OAUTH_ORIGIN}/bdrb2cprod.onmicrosoft.com/B2C_1A_RPSignUpSignInNewRoomv3.1/SelfAsserted",
                params={
                    "tx": "StateProperties=" + state_properties,
                    "p": "B2C_1A_RPSignUpSignInNewRoomv3.1",
                },
                headers={
                    "x-csrf-token": csrf_token,
                },
                data={
                    "request_type": "RESPONSE",
                    "signInName": email,
                    "password": password,
                },
            )
            response.raise_for_status()
            response_json = json.loads(await response.text())
            if response_json["status"] != "200":
                raise RemehaHomeAuthFailed

            # Request the authentication complete callback
            response = await self._session.get(
                f"{OAUTH_ORIGIN}/bdrb2cprod.onmicrosoft.com/B2C_1A_RPSignUpSignInNewRoomv3.1/api/CombinedSigninAndSignup/confirmed",
                params={
                    "rememberMe": "false",
                    "csrf_token": csrf_token,
                    "tx": "StateProperties=" + state_properties,
                    "p": "B2C_1A_RPSignUpSignInNewRoomv3.1",
                },
                allow_redirects=False,
            )
            response.raise_for_status()

            # Parse the callback url for the authorization code
            parsed_callback_url = urllib.parse.urlparse(response.headers["location"])
            query_string_dict = urllib.parse.parse_qs(parsed_callback_url.query)
            authorization_code = query_string_dict["code"][0]

            # Request a new token with the authorization code
            grant_params = {
                "grant_type": "authorization_code",
                "code": authorization_code,
                "redirect_uri": "com.b2c.remehaapp://login-callback",
                "code_verifier": code_challenge,
                "client_id": "6ce007c6-0628-419e-88f4-bee2e6418eec",
            }
            return await self._async_request_new_token(grant_params)

    async def _async_refresh_token(self, token: dict) -> dict:
        """Refresh a token."""
        grant_params = {
            "grant_type": "refresh_token",
            "refresh_token": token["refresh_token"],
            "client_id": "6ce007c6-0628-419e-88f4-bee2e6418eec",
        }
        with _safe_request_errors(OAUTH_ORIGIN):
            return await self._async_request_new_token(grant_params)

    async def async_generate_authorize_url(self, flow_id: str) -> str:
        """Generate a url for the user to authorize."""
        return ""

    async def _async_request_new_token(self, grant_params):
        """Call the OAuth2 token endpoint with specific grant paramters."""
        async with asyncio.timeout(30), self._session.post(
            f"{OAUTH_ORIGIN}/bdrb2cprod.onmicrosoft.com/oauth2/v2.0/token?p=B2C_1A_RPSignUpSignInNewRoomV3.1",
            data=grant_params,
            allow_redirects=True,
        ) as response:
            # NOTE: The OAuth2 token request sometimes returns a "400 Bad Request" response. The root cause of this
            #       problem has not been found, but this workaround allows you to reauthenticate at least. Otherwise
            #       Home Assitant would get stuck on refreshing the token forever.
            if response.status == 400:
                _LOGGER.error("OAuth token request returned HTTP %s", response.status)
                raise ConfigEntryAuthFailed("OAuth token request rejected")

            response.raise_for_status()
            try:
                token = await response.json()
                token["expires_in"] = int(token["expires_in"])
            except (KeyError, OverflowError, TypeError, ValueError):
                raise RemehaHomeInvalidToken("Invalid OAuth token response") from None

        return token
