"""The Remeha Home integration."""

from __future__ import annotations

from json import JSONDecodeError
import logging
import re

from aiohttp import ClientError, ClientResponseError, ContentTypeError
import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import (
    config_entry_oauth2_flow,
    config_validation as cv,
    device_registry,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .api import RemehaHomeAPI, RemehaHomeOAuth2Implementation
from .config_flow import RemehaHomeLoginFlowHandler
from .const import (
    DEFAULT_ENTRY_TITLE,
    DOMAIN,
    MAX_ENERGY_HISTORY_DAYS,
    SERVICE_GET_ENERGY_HISTORY,
)
from .coordinator import RemehaHomeUpdateCoordinator
from .energy import build_energy_history
from .holiday import (
    STORAGE_VERSION as HOLIDAY_STORAGE_VERSION,
    HolidayModeRestorer,
    storage_key as holiday_storage_key,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.WATER_HEATER,
]

PRODUCER_STORAGE_VERSION = 1
_EMAIL_TITLE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")

ENERGY_HISTORY_SCHEMA = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required("start_date"): cv.date,
        vol.Optional("end_date"): cv.date,
    }
)


def _producer_storage_key(entry: ConfigEntry) -> str:
    """Return the per-entry storage key for resolved producer IDs."""
    return f"{DOMAIN}.producer_ids_{entry.entry_id}"


def _device_entry_ids(device) -> tuple[str, ...] | set[str]:
    """Read owning config entry IDs on both HA 2025.1.4 and HA 2026.8+."""
    if hasattr(device, "config_entry_id"):
        return (device.config_entry_id,) if device.config_entry_id is not None else ()
    return device.config_entries


def _resolve_history_target(
    hass: HomeAssistant, device_id: str
) -> tuple[ConfigEntry, RemehaHomeAPI, RemehaHomeUpdateCoordinator, str]:
    """Locate the loaded entry and appliance ID for an appliance or heat-source device."""
    device = device_registry.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="energy_history_invalid_device"
        )
    entries = hass.data.get(DOMAIN, {})
    for entry_id in _device_entry_ids(device):
        if entry_id not in entries:
            continue
        entry = hass.config_entries.async_get_entry(entry_id)
        if entry is None:
            continue
        bundle = entries[entry_id]
        coordinator: RemehaHomeUpdateCoordinator = bundle["coordinator"]
        for identifier_domain, item_id in device.identifiers:
            if identifier_domain != DOMAIN:
                continue
            appliance_id = coordinator.appliance_id_for_item(item_id)
            if appliance_id is not None:
                return entry, bundle["api"], coordinator, appliance_id
    raise ServiceValidationError(
        translation_domain=DOMAIN, translation_key="energy_history_invalid_device"
    )


def _register_services(hass: HomeAssistant) -> None:
    """Register domain-level read-only actions once."""
    if hass.services.has_service(DOMAIN, SERVICE_GET_ENERGY_HISTORY):
        return

    async def _async_get_energy_history(call: ServiceCall) -> ServiceResponse:
        device_id = call.data["device_id"]
        start_date = call.data["start_date"]
        entry, api, coordinator, appliance_id = _resolve_history_target(hass, device_id)
        last_completed = coordinator.latest_completed_day()
        requested_end = call.data.get("end_date", last_completed)
        end_date = min(requested_end, last_completed)

        if start_date > last_completed:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="energy_history_start_after_completed",
            )
        if start_date > end_date:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="energy_history_invalid_range"
            )
        if (end_date - start_date).days + 1 > MAX_ENERGY_HISTORY_DAYS:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="energy_history_range_too_large",
            )

        try:
            response = await api.async_get_daily_consumption_range(
                appliance_id, start_date, end_date
            )
            records = response["data"]
            appliance = coordinator.get_by_id(appliance_id) or {}
            return build_energy_history(
                records,
                appliance_id,
                start_date,
                end_date,
                requested_end_date=requested_end,
                device_id=device_id,
                calorific_value=appliance.get("gasCalorificValue"),
                resolver=coordinator.producer_ids,
                appliance_type=appliance.get("applianceType"),
            )
        except ConfigEntryAuthFailed:
            entry.async_start_reauth(hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="energy_history_failed"
            ) from None
        except (ContentTypeError, JSONDecodeError, UnicodeDecodeError):
            _LOGGER.warning("Could not decode energy history response as JSON")
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="energy_history_failed"
            ) from None
        except ClientResponseError as err:
            if err.status == 401:
                entry.async_start_reauth(hass)
            _LOGGER.warning("Energy history request returned HTTP %s", err.status)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="energy_history_failed"
            ) from None
        except (ClientError, KeyError, TimeoutError, TypeError, ValueError):
            _LOGGER.warning("Energy history request failed")
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="energy_history_failed"
            ) from None

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_ENERGY_HISTORY,
        _async_get_energy_history,
        schema=ENERGY_HISTORY_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up Remeha Home."""
    hass.data.setdefault(DOMAIN, {})

    RemehaHomeLoginFlowHandler.async_register_implementation(
        hass,
        RemehaHomeOAuth2Implementation(async_get_clientsession(hass)),
    )
    _register_services(hass)

    return True


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Replace legacy email titles before Home Assistant can log them during setup."""
    if entry.version != RemehaHomeLoginFlowHandler.VERSION:
        return False

    if entry.minor_version < 2:
        title = entry.title
        # Older entries did not record whether the title was set through sign-in.
        if _EMAIL_TITLE.fullmatch(title.strip()):
            title = DEFAULT_ENTRY_TITLE
        hass.config_entries.async_update_entry(entry, title=title, minor_version=2)

    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry):
    """Set up Remeha Home from a config entry."""
    implementation = (
        await config_entry_oauth2_flow.async_get_config_entry_implementation(
            hass, entry
        )
    )

    oauth_session = config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)
    api = RemehaHomeAPI(oauth_session)
    coordinator = RemehaHomeUpdateCoordinator(hass, api, entry)

    producer_store: Store[dict[str, dict[str, str]]] = Store(
        hass,
        PRODUCER_STORAGE_VERSION,
        _producer_storage_key(entry),
        atomic_writes=True,
    )
    saved_ids = await producer_store.async_load()
    coordinator.load_producer_ids(saved_ids)

    async def _async_save_producer_ids(assignments: dict[str, dict[str, str]]) -> bool:
        try:
            await producer_store.async_save(assignments)
        except Exception:
            _LOGGER.warning("Could not save heat source IDs")
            return False
        return True

    coordinator.on_producer_ids_changed = _async_save_producer_ids

    holiday_restorer = HolidayModeRestorer(hass, entry, coordinator, api)
    await holiday_restorer.async_load()
    coordinator.on_holiday_zone_command = holiday_restorer.async_preserve_zone

    await coordinator.async_config_entry_first_refresh()
    entry.async_on_unload(holiday_restorer.handle_unload)
    entry.async_on_unload(
        coordinator.async_add_listener(holiday_restorer.handle_coordinator_update)
    )
    # Capture initial state from the first refresh (before listeners were attached).
    holiday_restorer.handle_coordinator_update()

    hass.data[DOMAIN][entry.entry_id] = {
        "api": api,
        "coordinator": coordinator,
    }

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data[DOMAIN].pop(entry.entry_id)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove persisted state when deleting the config entry."""
    await Store(
        hass,
        PRODUCER_STORAGE_VERSION,
        _producer_storage_key(entry),
        atomic_writes=True,
    ).async_remove()
    await Store(
        hass,
        HOLIDAY_STORAGE_VERSION,
        holiday_storage_key(entry),
        atomic_writes=True,
    ).async_remove()
