"""Verify hot water controls and their visible Home Assistant state."""

import asyncio
import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from homeassistant.const import ATTR_ENTITY_ID
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry

from custom_components.remeha_home_hitmarten.api import RemehaHomeAPI
from custom_components.remeha_home_hitmarten.const import DOMAIN
from remeha_fixtures import HomeAssistantTestCase, load_fixture, make_config_entry

ZONE_ID = "test-hot-water-zone"


class HotWaterTestCase(HomeAssistantTestCase):
    """Load one synthetic hot water zone and call services on its entities."""

    async def load_zone(self, kind: str, **changes) -> None:
        """Start with a tank or combi and independent data for later polls."""
        zone = load_fixture("hot_water_zones.json")[kind] | changes
        dashboard = load_fixture("dashboard.json")
        dashboard["appliances"][0]["hotWaterZones"] = [zone]
        self.api.async_get_dashboard.return_value = dashboard
        entry = make_config_entry("Test Home", minor_version=2)
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()
        self.coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        next_dashboard = deepcopy(dashboard)
        self.polled_zone = next_dashboard["appliances"][0]["hotWaterZones"][0]
        self.api.async_get_dashboard.side_effect = lambda: deepcopy(next_dashboard)
        self.api.reset_mock()

    def entity_id(self, platform: str, suffix: str = "") -> str | None:
        """Find a registered entity through its unique ID."""
        return entity_registry.async_get(self.hass).async_get_entity_id(
            platform, DOMAIN, f"{DOMAIN}_{ZONE_ID}{suffix}"
        )


class WaterHeaterTest(HotWaterTestCase):
    """Run water heater services against a synthetic dashboard."""

    async def call(self, service: str, **kwargs) -> None:
        """Wait for a water heater service to finish."""
        await self.hass.services.async_call(
            "water_heater",
            service,
            {ATTR_ENTITY_ID: self.entity_id("water_heater"), **kwargs},
            blocking=True,
        )

    def assert_heater(self, mode: str, target: float, limits: tuple[float, float]) -> None:
        """Check the published mode, setpoint and limits."""
        state = self.hass.states.get(self.entity_id("water_heater"))
        self.assertEqual(state.state, mode)
        self.assertEqual(state.attributes["temperature"], target)
        self.assertEqual((state.attributes["min_temp"], state.attributes["max_temp"]), limits)

    async def test_setpoint_for_each_mode(self) -> None:
        """Show and change the setpoint that applies, and only use Comfort on a combi."""
        comfort, eco = (40, 65), (10, 60)
        cases = (
            ("tank", "Scheduling", 45, "schedule", 45, eco, "reduced"),
            ("tank", "Scheduling", 55, "schedule", 55, comfort, "comfort"),
            ("tank", "Boost", 55, "schedule", 55, comfort, "comfort"),
            ("tank", "ContinuousComfort", 55, "comfort", 55, comfort, "comfort"),
            ("tank", "Off", 45, "eco", 45, eco, "reduced"),
            ("combi", "Scheduling", 60, "schedule", 60, comfort, "comfort"),
            ("combi", "Off", 60, "eco", 60, comfort, "comfort"),
        )
        await self.load_zone("tank")
        fixtures = load_fixture("hot_water_zones.json")
        for kind, remeha_mode, applied, mode, target, limits, activity in cases:
            with self.subTest(kind=kind, mode=remeha_mode, applied=applied):
                self.polled_zone.update(
                    fixtures[kind], dhwZoneMode=remeha_mode, targetSetpoint=applied
                )
                await self.coordinator.async_refresh()
                self.assert_heater(mode, target, limits)

                self.api.async_set_hot_water_setpoint.reset_mock()
                with patch.object(self.coordinator, "async_refresh"):
                    await self.call("set_temperature", temperature=50)
                self.api.async_set_hot_water_setpoint.assert_awaited_once_with(
                    ZONE_ID, activity, 50
                )
                self.assert_heater(mode, 50, limits)

    async def test_combi_without_measurement_or_eco_setpoint(self) -> None:
        """A combi keeps its controls and the existing temperature sensor ID."""
        await self.load_zone("combi", dhwZoneMode="Off", reducedSetpoint=None)
        self.assert_heater("eco", 60, (40, 65))
        state = self.hass.states.get(self.entity_id("water_heater"))
        self.assertIsNone(state.attributes["current_temperature"])
        self.assertIsNotNone(self.entity_id("sensor", "_dhwTemperature"))

    async def test_zone_without_controls(self) -> None:
        """Do not offer controls unless the zone reports mode, setpoint and limits."""
        await self.load_zone("tank", setPointRanges=None)
        self.assertIsNone(self.entity_id("water_heater"))
        self.assertIsNotNone(self.entity_id("sensor", "_dhwTemperature"))

    async def test_mode_changes(self) -> None:
        """Each mode uses its own endpoint and requests a fresh dashboard."""
        await self.load_zone("tank")
        for mode, endpoint in (
            ("comfort", "continuous-comfort"),
            ("eco", "anti-frost"),
            ("schedule", "schedule"),
        ):
            with self.subTest(mode=mode):
                self.api.async_set_hot_water_mode.reset_mock()
                with patch.object(self.coordinator, "async_refresh") as refresh:
                    await self.call("set_operation_mode", operation_mode=mode)
                self.api.async_set_hot_water_mode.assert_awaited_once_with(ZONE_ID, endpoint)
                refresh.assert_awaited_once_with()
                self.assertEqual(
                    self.hass.states.get(self.entity_id("water_heater")).state, mode
                )

    async def test_temperature_with_mode(self) -> None:
        """Select the requested mode first so its own setpoint is changed."""
        await self.load_zone("tank")
        self.polled_zone["dhwZoneMode"] = "ContinuousComfort"
        await self.call("set_temperature", temperature=62, operation_mode="comfort")
        self.api.async_set_hot_water_mode.assert_awaited_once_with(ZONE_ID, "continuous-comfort")
        self.api.async_set_hot_water_setpoint.assert_awaited_once_with(ZONE_ID, "comfort", 62)

    async def test_temperature_with_schedule_after_eco(self) -> None:
        """Use the setpoint the schedule now applies, not the one left from Eco."""
        await self.load_zone("tank")
        self.polled_zone["dhwZoneMode"] = "Off"
        await self.call("set_operation_mode", operation_mode="eco")
        self.polled_zone.update(dhwZoneMode="Scheduling", targetSetpoint=55)
        await self.call("set_temperature", temperature=50, operation_mode="schedule")
        self.api.async_set_hot_water_setpoint.assert_awaited_once_with(ZONE_ID, "comfort", 50)

    async def test_combined_write_keeps_its_mode(self) -> None:
        """A queued change to Eco must not redirect a Comfort setpoint."""
        await self.load_zone("tank")

        async def change_mode(zone_id, endpoint):
            await asyncio.sleep(0)
            self.polled_zone["dhwZoneMode"] = (
                "ContinuousComfort" if endpoint == "continuous-comfort" else "Off"
            )

        self.api.async_set_hot_water_mode.side_effect = change_mode
        await asyncio.gather(
            self.call("set_temperature", operation_mode="comfort", temperature=50),
            self.call("set_operation_mode", operation_mode="eco"),
        )
        self.api.async_set_hot_water_setpoint.assert_awaited_once_with(ZONE_ID, "comfort", 50)
        self.assert_heater("eco", 45, (10, 60))

    async def test_unconfirmed_schedule_stops_temperature_write(self) -> None:
        """Cached data after a timeout cannot tell which setpoint the schedule uses."""
        await self.load_zone("tank", dhwZoneMode="Off")
        self.api.async_get_dashboard.side_effect = TimeoutError()
        with self.assertRaises(HomeAssistantError):
            await self.call("set_temperature", operation_mode="schedule", temperature=52)
        with self.assertRaises(HomeAssistantError):
            await self.call("set_temperature", temperature=52)
        self.api.async_set_hot_water_setpoint.assert_not_called()

    async def test_mode_not_yet_applied(self) -> None:
        """A delayed dashboard must not redirect a Comfort write to Eco."""
        await self.load_zone("tank", dhwZoneMode="Off")
        with self.assertRaises(HomeAssistantError):
            await self.call("set_temperature", operation_mode="comfort", temperature=52)
        self.api.async_set_hot_water_setpoint.assert_not_called()

    async def test_temperature_outside_limits(self) -> None:
        """Reject a temperature outside the active setpoint's limits without a request."""
        await self.load_zone("tank")
        with self.assertRaises(ServiceValidationError):
            await self.call("set_temperature", temperature=62)
        self.assertEqual(self.api.mock_calls, [])
        self.assert_heater("schedule", 45, (10, 60))

    async def test_rejected_writes_restore_state(self) -> None:
        """Overlapping rejected writes all return to the last confirmed state."""
        await self.load_zone("tank", dhwZoneMode="Boost")
        errors = [ConnectionError(), TimeoutError()]
        shown = []

        def reject(error):
            async def request(*args):
                shown.append(self.hass.states.get(self.entity_id("water_heater")))
                await asyncio.sleep(0)
                raise error

            return request

        self.api.async_set_hot_water_mode.side_effect = reject(errors[0])
        self.api.async_set_hot_water_setpoint.side_effect = reject(errors[1])
        results = await asyncio.gather(
            self.call("set_operation_mode", operation_mode="eco"),
            self.call("set_temperature", temperature=50),
            return_exceptions=True,
        )
        self.assertEqual(results, errors)
        self.assertEqual([state.state for state in shown], ["eco", "schedule"])
        self.assertEqual(shown[1].attributes["temperature"], 50)
        self.assert_heater("schedule", 55, (40, 65))
        zone = self.coordinator.get_by_id(ZONE_ID)
        self.assertEqual(zone, self.polled_zone)


class BoostSwitchTest(HotWaterTestCase):
    """Start and stop a boost through the Home Assistant switch services."""

    async def call(self, service: str) -> None:
        """Wait for a switch service to finish."""
        await self.hass.services.async_call(
            "switch", service, {ATTR_ENTITY_ID: self.entity_id("switch", "_boost")}, blocking=True
        )

    def assert_boost(self, switch: str, heater: str, minutes: int | None = None) -> None:
        """Check the switch, its remaining time and the mode of the water heater."""
        state = self.hass.states.get(self.entity_id("switch", "_boost"))
        self.assertEqual(state.state, switch)
        self.assertEqual(state.attributes.get("remaining_minutes"), minutes)
        self.assertEqual(self.hass.states.get(self.entity_id("water_heater")).state, heater)

    async def test_start_and_stop(self) -> None:
        """Start from the schedule, show the remaining time and return to the schedule."""
        await self.load_zone("tank")
        await self.call("turn_off")
        self.assertEqual(self.api.mock_calls, [])

        self.polled_zone.update(
            dhwZoneMode="Boost", boostModeEndTime="2026-10-22T13:11:59.2692621Z"
        )
        now = datetime(2026, 10, 22, 12, 42, 30, tzinfo=UTC)
        with patch(f"custom_components.{DOMAIN}.switch.dt_util.utcnow", return_value=now):
            await self.call("turn_on")
            self.assert_boost("on", "schedule", 30)
        self.api.async_set_hot_water_mode.assert_awaited_once_with(ZONE_ID, "boost")

        self.api.reset_mock()
        await self.call("turn_on")
        self.assertEqual(self.api.mock_calls, [])
        self.polled_zone.update(dhwZoneMode="Scheduling", boostModeEndTime=None)
        await self.call("turn_off")
        self.api.async_set_hot_water_mode.assert_awaited_once_with(ZONE_ID, "schedule")
        # The stop followed a recent refresh, yet its result must already be visible.
        self.assert_boost("off", "schedule")

    async def test_boost_waits_for_rejected_schedule(self) -> None:
        """Do not start Boost using the heater's unconfirmed Schedule mode."""
        await self.load_zone("tank", dhwZoneMode="Off")

        async def reject(zone_id, endpoint):
            await asyncio.sleep(0)
            raise ConnectionError()

        self.api.async_set_hot_water_mode.side_effect = reject
        results = await asyncio.gather(
            self.hass.services.async_call(
                "water_heater", "set_operation_mode",
                {ATTR_ENTITY_ID: self.entity_id("water_heater"), "operation_mode": "schedule"},
                blocking=True,
            ),
            self.call("turn_on"),
            return_exceptions=True,
        )
        self.assertIsInstance(results[0], ConnectionError)
        self.assertIsInstance(results[1], ServiceValidationError)
        self.api.async_set_hot_water_mode.assert_awaited_once_with(ZONE_ID, "schedule")

    async def test_unreported_end_time(self) -> None:
        """Omit the remaining time when the cloud has no end time."""
        await self.load_zone("tank", dhwZoneMode="Boost")
        for end_time in (None, "0001-01-01T00:00:00Z"):
            with self.subTest(end_time=end_time):
                self.polled_zone.update(dhwZoneMode="Boost", boostModeEndTime=end_time)
                await self.coordinator.async_refresh()
                self.assert_boost("on", "schedule")

    async def test_start_outside_schedule(self) -> None:
        """Reject a boost from Comfort or Eco without a cloud request."""
        await self.load_zone("tank")
        for mode, heater in (("ContinuousComfort", "comfort"), ("Off", "eco")):
            with self.subTest(mode=mode):
                self.polled_zone["dhwZoneMode"] = mode
                await self.coordinator.async_refresh()
                with self.assertRaises(ServiceValidationError):
                    await self.call("turn_on")
                self.api.async_set_hot_water_mode.assert_not_called()
                self.assert_boost("off", heater)

    async def test_rejected_start_and_stop(self) -> None:
        """Keep the confirmed state when the cloud rejects a boost request."""
        await self.load_zone("tank")
        self.api.async_set_hot_water_mode.side_effect = ConnectionError()
        for mode, service, state in (
            ("Scheduling", "turn_on", "off"),
            ("Boost", "turn_off", "on"),
        ):
            with self.subTest(service=service):
                self.polled_zone["dhwZoneMode"] = mode
                await self.coordinator.async_refresh()
                with self.assertRaises(ConnectionError):
                    await self.call(service)
                self.assert_boost(state, "schedule")

    async def test_unsupported_zone(self) -> None:
        """Offer no Boost switch without the capability."""
        await self.load_zone("tank", capabilityBoostMode=False)
        self.assertIsNone(self.entity_id("switch", "_boost"))
        self.assertIsNotNone(self.entity_id("water_heater"))


class HotWaterRequestTest(IsolatedAsyncioTestCase):
    """Check the hot water requests sent to the cloud."""

    async def test_requests(self) -> None:
        """Mode requests have no body and setpoints use the matching field."""
        api = RemehaHomeAPI()
        with patch.object(api, "_async_api_request") as request:
            await api.async_set_hot_water_mode("zone", "anti-frost")
            request.assert_awaited_once_with("POST", "/hot-water-zones/zone/modes/anti-frost")
            for activity in ("comfort", "reduced"):
                with self.subTest(activity=activity):
                    request.reset_mock()
                    await api.async_set_hot_water_setpoint("zone", activity, 50.0)
                    request.assert_awaited_once_with(
                        "POST",
                        f"/hot-water-zones/zone/{activity}-setpoint",
                        json={f"{activity}Setpoint": 50.0},
                    )


class TranslationTest(TestCase):
    """Check that translated errors survive merging new services."""

    def test_error_translations(self) -> None:
        """Reject duplicate keys and missing errors in every language."""
        def unique_keys(pairs):
            self.assertEqual(len(pairs), len(dict(pairs)))
            return dict(pairs)

        translations = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN / "translations"
        loaded = {
            lang: json.loads(
                (translations / f"{lang}.json").read_text(encoding="utf-8"),
                object_pairs_hook=unique_keys,
            )
            for lang in ("en", "fr", "nl")
        }
        expected_exceptions = set(loaded["en"]["exceptions"])
        expected_services = set(loaded["en"]["services"])
        for lang, data in loaded.items():
            with self.subTest(lang=lang):
                errors = data["exceptions"]
                self.assertEqual(set(errors), expected_exceptions)
                for value in errors.values():
                    self.assertTrue(value["message"])
                services = data["services"]
                self.assertEqual(set(services), expected_services)
                for svc_key, expected_svc in loaded["en"]["services"].items():
                    self.assertTrue(services[svc_key]["name"])
                    self.assertTrue(services[svc_key]["description"])
                    self.assertEqual(
                        set(services[svc_key].get("fields", {})),
                        set(expected_svc.get("fields", {})),
                    )
