"""Platform for Remeha Home configuration number controls."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from math import isfinite

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory, PRECISION_HALVES, UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import RemehaHomeAPI
from .const import DOMAIN
from .coordinator import RemehaHomeUpdateCoordinator


def _valid_number(value: object) -> float | None:
    """Return a finite float, rejecting booleans and non-numeric values."""
    if isinstance(value, int | float) and not isinstance(value, bool) and isfinite(value):
        return float(value)
    return None


def _align_to_step(value: float, minimum: float, step: float) -> float | None:
    """Snap tiny float-step noise to an exact step, or return None if off-step."""
    try:
        dec_val = Decimal(str(value))
        dec_min = Decimal(str(minimum))
        dec_step = Decimal(str(step))
        steps = round((dec_val - dec_min) / dec_step)
        snapped = dec_min + steps * dec_step
    except (InvalidOperation, ZeroDivisionError, OverflowError):
        return None
    if abs(snapped - dec_val) > Decimal("1e-6"):
        return None
    result = float(snapped)
    return result if isfinite(result) else None


def _validate_value(
    value: object,
    minimum: float,
    maximum: float,
    step: float,
    range_error_key: str,
    placeholders: dict[str, str],
) -> float:
    """Reject non-finite, bool, out-of-range, and off-step numeric writes."""
    numeric = _valid_number(value)
    if numeric is None or numeric < minimum or numeric > maximum:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key=range_error_key,
            translation_placeholders=placeholders,
        )
    aligned = _align_to_step(numeric, minimum, step)
    if aligned is None:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="value_not_multiple_of_step",
            translation_placeholders={"step": str(step)},
        )
    return aligned


@dataclass(frozen=True)
class _CurveParam:
    """Map one heating-curve control to its Remeha API fields."""

    key: str
    name: str
    value_key: str
    min_key: str
    max_key: str
    step_key: str
    unit: str | None = None
    device_class: NumberDeviceClass | None = None
    icon: str | None = None


_CURVE_PARAMS = (
    _CurveParam(
        key="heating_curve_slope",
        name="Heating Curve Slope",
        value_key="slope",
        min_key="minimumSlope",
        max_key="maximumSlope",
        step_key="incrementSlope",
        icon="mdi:chart-line",
    ),
    _CurveParam(
        key="heating_curve_base_setpoint",
        name="Heating Curve Base Setpoint",
        value_key="baseSetpoint",
        min_key="minimumBaseSetpoint",
        max_key="maximumBaseSetpoint",
        step_key="incrementBaseSetpoint",
        unit=UnitOfTemperature.CELSIUS,
        device_class=NumberDeviceClass.TEMPERATURE,
    ),
)


def _curve_limits(data: dict | None, param: _CurveParam) -> tuple[float, float, float] | None:
    """Return validated (min, max, step) when all limits and both values exist."""
    if not isinstance(data, dict):
        return None
    if _valid_number(data.get("slope")) is None or _valid_number(data.get("baseSetpoint")) is None:
        return None
    minimum = _valid_number(data.get(param.min_key))
    maximum = _valid_number(data.get(param.max_key))
    step = _valid_number(data.get(param.step_key))
    if minimum is None or maximum is None or step is None:
        return None
    if minimum > maximum or step <= 0:
        return None
    return minimum, maximum, step


def _activity_limits(
    activity: dict | None, zone: dict | None
) -> tuple[float, float, float] | None:
    """Return (min, max, step) for an activity, falling back to the zone limits.

    Remeha reports `setPointMin`, `setPointMax` and `increment` per activity. A
    limit the activity leaves out comes from the zone, and the step defaults to 0.5.
    """
    if not isinstance(activity, dict):
        return None
    zone = zone if isinstance(zone, dict) else {}
    limits = []
    for key in ("setPointMin", "setPointMax"):
        value = _valid_number(activity.get(key))
        limits.append(value if value is not None else _valid_number(zone.get(key)))
    minimum, maximum = limits
    if minimum is None or maximum is None or minimum > maximum:
        return None
    step = _valid_number(activity.get("increment"))
    if step is None or step <= 0:
        step = PRECISION_HALVES
    return minimum, maximum, step


def _valid_heating_activities(entries: list[dict] | None) -> list[dict] | None:
    """Return Heating entries only when all are complete and uniquely numbered."""
    if not entries:
        return None
    heating = [
        item for item in entries if isinstance(item, dict) and item.get("type") == "Heating"
    ]
    if not heating:
        return None
    seen: set[int] = set()
    for item in heating:
        number = item.get("activityNumber")
        if isinstance(number, bool) or not isinstance(number, int) or number in seen:
            return None
        if _valid_number(item.get("temperature")) is None:
            return None
        seen.add(number)
    return heating


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up Remeha Home heating-curve and activity temperature numbers."""
    api: RemehaHomeAPI = hass.data[DOMAIN][entry.entry_id]["api"]
    coordinator: RemehaHomeUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]
    added: set[tuple[str, str]] = set()

    @callback
    def _add_supported_entities() -> None:
        entities: list[NumberEntity] = []
        for appliance in (coordinator.data or {}).get("appliances", []):
            for zone in appliance["climateZones"]:
                zone_id = zone["climateZoneId"]
                curve = coordinator.get_heating_curve(zone_id)
                for param in _CURVE_PARAMS:
                    ident = (zone_id, param.key)
                    if ident not in added and _curve_limits(curve, param) is not None:
                        added.add(ident)
                        entities.append(
                            RemehaHomeHeatingCurveNumber(api, coordinator, zone_id, param)
                        )

                heating = _valid_heating_activities(coordinator.get_activities(zone_id))
                if heating is None:
                    continue
                for activity in heating:
                    name = activity.get("name")
                    if not isinstance(name, str) or not name.strip():
                        continue
                    if _activity_limits(activity, zone) is None:
                        continue
                    number = activity["activityNumber"]
                    ident = (zone_id, f"activity_{number}_temperature")
                    if ident not in added:
                        added.add(ident)
                        entities.append(
                            RemehaHomeActivityNumber(
                                api, coordinator, zone_id, number, name.strip()
                            )
                        )
        if entities:
            async_add_entities(entities)

    _add_supported_entities()
    entry.async_on_unload(coordinator.async_add_listener(_add_supported_entities))


class RemehaHomeHeatingCurveNumber(CoordinatorEntity, NumberEntity):
    """One heating-curve parameter, writing slope and base setpoint together."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        api: RemehaHomeAPI,
        coordinator: RemehaHomeUpdateCoordinator,
        climate_zone_id: str,
        param: _CurveParam,
    ) -> None:
        """Create a heating-curve number entity."""
        super().__init__(coordinator)
        self.api = api
        self.climate_zone_id = climate_zone_id
        self._param = param
        self._attr_unique_id = f"{DOMAIN}_{climate_zone_id}_{param.key}"
        self._attr_name = param.name
        self._attr_native_unit_of_measurement = param.unit
        self._attr_device_class = param.device_class
        self._attr_icon = param.icon

    @property
    def _curve(self) -> dict | None:
        return self.coordinator.get_heating_curve(self.climate_zone_id)

    @property
    def available(self) -> bool:
        """Require both values and valid limits so writes never guess parameters."""
        return super().available and _curve_limits(self._curve, self._param) is not None

    @property
    def native_value(self) -> float | None:
        """Return the current heating-curve parameter value."""
        return _valid_number((self._curve or {}).get(self._param.value_key))

    @property
    def native_min_value(self) -> float:
        """Return the reported minimum, with a placeholder only while unavailable."""
        limits = _curve_limits(self._curve, self._param)
        return 0.0 if limits is None else limits[0]

    @property
    def native_max_value(self) -> float:
        """Return the reported maximum, with a placeholder only while unavailable."""
        limits = _curve_limits(self._curve, self._param)
        return 100.0 if limits is None else limits[1]

    @property
    def native_step(self) -> float:
        """Return the reported step, with a placeholder only while unavailable."""
        limits = _curve_limits(self._curve, self._param)
        return 0.1 if limits is None else limits[2]

    @property
    def device_info(self) -> DeviceInfo:
        """Link to the climate zone device."""
        return self.coordinator.get_device_info(self.climate_zone_id)

    async def async_set_native_value(self, value: float) -> None:
        """Serialize writes per zone and keep the confirmed pair in cache."""
        async with self.coordinator.heating_curve_locks[self.climate_zone_id]:
            data = self._curve
            limits = _curve_limits(data, self._param)
            if not super().available or data is None or limits is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="heating_curve_unavailable"
                )
            slope = _valid_number(data.get("slope"))
            base = _valid_number(data.get("baseSetpoint"))
            if slope is None or base is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="heating_curve_unavailable"
                )
            minimum, maximum, step = limits
            validated = _validate_value(
                value,
                minimum,
                maximum,
                step,
                "heating_curve_out_of_range",
                {"min_value": str(minimum), "max_value": str(maximum)},
            )
            if self._param.value_key == "slope":
                slope = validated
            else:
                base = validated
            await self.api.async_set_heating_curve(self.climate_zone_id, slope, base)
            self.coordinator.record_heating_curve_write(self.climate_zone_id, slope, base)


class RemehaHomeActivityNumber(CoordinatorEntity, NumberEntity):
    """One heating activity temperature, writing all heating activities together."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG
    _attr_device_class = NumberDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_mode = NumberMode.BOX

    def __init__(
        self,
        api: RemehaHomeAPI,
        coordinator: RemehaHomeUpdateCoordinator,
        climate_zone_id: str,
        activity_number: int,
        activity_name: str,
    ) -> None:
        """Create a heating activity temperature number entity."""
        super().__init__(coordinator)
        self.api = api
        self.climate_zone_id = climate_zone_id
        self.activity_number = activity_number
        self._attr_unique_id = (
            f"{DOMAIN}_{climate_zone_id}_activity_{activity_number}_temperature"
        )
        self._attr_name = f"{activity_name} Temperature"

    def _heating_activities(self) -> list[dict] | None:
        """Return all Heating activities only when complete and uniquely numbered."""
        heating = _valid_heating_activities(
            self.coordinator.get_activities(self.climate_zone_id)
        )
        if heating is None:
            return None
        if not any(item["activityNumber"] == self.activity_number for item in heating):
            return None
        return heating

    def _activity(self, heating: list[dict] | None) -> dict | None:
        """Return this activity from a validated list of heating activities."""
        if heating is None:
            return None
        return next(
            (item for item in heating if item["activityNumber"] == self.activity_number),
            None,
        )

    @property
    def _limits(self) -> tuple[float, float, float] | None:
        """Return this activity's limits and step, falling back to the zone's limits."""
        return _activity_limits(
            self._activity(self._heating_activities()),
            self.coordinator.get_by_id(self.climate_zone_id),
        )

    @property
    def available(self) -> bool:
        """Require complete heating activities and valid limits for this activity."""
        return super().available and self._limits is not None

    @property
    def native_value(self) -> float | None:
        """Return this heating activity's current temperature."""
        activity = self._activity(self._heating_activities())
        return _valid_number(activity.get("temperature")) if activity is not None else None

    @property
    def native_min_value(self) -> float:
        """Return the activity's minimum temperature, with a placeholder while unavailable."""
        limits = self._limits
        return 5.0 if limits is None else limits[0]

    @property
    def native_max_value(self) -> float:
        """Return the activity's maximum temperature, with a placeholder while unavailable."""
        limits = self._limits
        return 30.0 if limits is None else limits[1]

    @property
    def native_step(self) -> float:
        """Return the activity's temperature step, 0.5 unless Remeha reports another."""
        limits = self._limits
        return PRECISION_HALVES if limits is None else limits[2]

    @property
    def device_info(self) -> DeviceInfo:
        """Link to the climate zone device."""
        return self.coordinator.get_device_info(self.climate_zone_id)

    async def async_set_native_value(self, value: float) -> None:
        """Serialize writes per zone and keep written heating temperatures in cache."""
        async with self.coordinator.activity_locks[self.climate_zone_id]:
            limits = self._limits
            heating = self._heating_activities()
            if not super().available or limits is None or heating is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="activities_unavailable"
                )
            minimum, maximum, step = limits
            validated = _validate_value(
                value,
                minimum,
                maximum,
                step,
                "activity_temperature_out_of_range",
                {"min_temp": str(minimum), "max_temp": str(maximum)},
            )
            payload: list[dict[str, int | float]] = []
            for item in heating:
                current = _valid_number(item.get("temperature"))
                if current is None:
                    raise HomeAssistantError(
                        translation_domain=DOMAIN, translation_key="activities_unavailable"
                    )
                payload.append(
                    {
                        "activityNumber": item["activityNumber"],
                        "temperature": (
                            validated
                            if item["activityNumber"] == self.activity_number
                            else current
                        ),
                    }
                )
            await self.api.async_set_heating_activities(self.climate_zone_id, payload)
            self.coordinator.record_heating_activities_write(self.climate_zone_id, payload)
