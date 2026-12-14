"""Load the integration in Home Assistant with a simulated appliance."""

import json
from unittest.mock import ANY

from homeassistant.components.climate.const import ATTR_CURRENT_TEMPERATURE
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import ATTR_TEMPERATURE, STATE_UNAVAILABLE
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.loader import async_get_integration

from custom_components.remeha_home_hitmarten.const import DOMAIN
from remeha_fixtures import (
    CLOUD_ERROR_MARKER,
    HomeAssistantTestCase,
    cloud_response_error,
    dashboard_unauthorized_error,
    load_fixture,
    make_config_entry,
    mock_remeha_api,
)


class ConfigEntryFirstRefreshTest(HomeAssistantTestCase):
    """Exercise setup without a cached dashboard."""

    async def test_transient_first_refresh_schedules_retry(self) -> None:
        """A missing first snapshot leaves Home Assistant waiting to retry setup."""
        self.api.async_get_dashboard.side_effect = TimeoutError(CLOUD_ERROR_MARKER)
        entry = make_config_entry("Test Home", minor_version=2)
        with self.assertLogs(level="DEBUG") as logs:
            await self.hass.config_entries.async_add(entry)
            await self.hass.async_block_till_done()

        self.assertEqual(entry.state, ConfigEntryState.SETUP_RETRY)
        self.assertNotIn(entry.entry_id, self.hass.data[DOMAIN])
        self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))


class ConfigEntryMigrationTest(HomeAssistantTestCase):
    """Exercise legacy title migration before Home Assistant polls the API."""

    async def test_migration_removes_email_title_before_setup_failure(self) -> None:
        """A first-poll auth failure logs the migrated title."""
        email = "synthetic-account@example.invalid"
        entry = make_config_entry(email, minor_version=1)
        original_data = dict(entry.data)
        entry_id = entry.entry_id
        self.api.async_get_dashboard.side_effect = dashboard_unauthorized_error()

        with self.assertLogs(level="DEBUG") as logs:
            await self.hass.config_entries.async_add(entry)
            await self.hass.async_block_till_done()

        self.assertEqual(entry.title, "Remeha Home")
        self.assertEqual((entry.version, entry.minor_version), (1, 2))
        self.assertEqual(entry.entry_id, entry_id)
        self.assertEqual(entry.data, original_data)
        self.assertEqual(entry.unique_id, DOMAIN)
        log_output = "\n".join(logs.output)
        self.assertIn("could not authenticate", log_output)
        self.assertNotIn(email, log_output)
        self.assertNotIn(CLOUD_ERROR_MARKER, log_output)
        self.api.async_get_dashboard.assert_awaited_once_with()

    async def test_migration_preserves_custom_title(self) -> None:
        """Names that are not standalone email addresses survive migration."""
        entry = make_config_entry("Heat pump @ home", minor_version=1)
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()

        self.assertEqual(entry.title, "Heat pump @ home")
        self.assertEqual(entry.minor_version, 2)
        self.assertEqual(entry.state, ConfigEntryState.LOADED)


class ConfigEntryTest(HomeAssistantTestCase):
    """Exercise the config entry lifecycle through Home Assistant."""

    async def asyncSetUp(self) -> None:
        """Load a preconfigured entry in Home Assistant."""
        await super().asyncSetUp()

        self.entry = make_config_entry(
            "synthetic-account@example.invalid", minor_version=2
        )
        hass = self.hass
        await hass.config_entries.async_add(self.entry)
        await hass.async_block_till_done()
        self.assertEqual(self.entry.state, ConfigEntryState.LOADED)
        self.api.async_get_dashboard.assert_awaited_once_with()
        self.registry = entity_registry.async_get(hass)

    async def test_config_entry_registers_entities(self) -> None:
        """Load a climate zone, appliance sensors and hot water zone."""
        expected_entities = (
            ("climate", "test-climate-zone", "auto"),
            ("switch", "test-climate-zone_firePlaceModeActive", "off"),
            ("sensor", "test-appliance_waterPressure", "1.6"),
            ("sensor", "test-hot-water-zone_dhwTemperature", "51.0"),
        )
        for platform, unique_id, expected_state in expected_entities:
            with self.subTest(platform=platform, unique_id=unique_id):
                entity_id = self.registry.async_get_entity_id(
                    platform, DOMAIN, f"{DOMAIN}_{unique_id}"
                )
                self.assertIsNotNone(entity_id)
                state = self.hass.states.get(entity_id)
                self.assertIsNotNone(state)
                self.assertEqual(state.state, expected_state)
                if platform == "climate":
                    self.assertEqual(state.attributes[ATTR_CURRENT_TEMPERATURE], 19.5)
                    self.assertEqual(state.attributes[ATTR_TEMPERATURE], 20.0)

        for unique_id in (
            "test-climate-zone_activeComfortDemand",
            "test-hot-water-zone_dhwStatus",
        ):
            with self.subTest(binary_sensor=unique_id):
                entity_id = self.registry.async_get_entity_id(
                    "binary_sensor", DOMAIN, f"{DOMAIN}_{unique_id}"
                )
                self.assertIsNotNone(entity_id)
                self.assertEqual(
                    self.registry.async_get(entity_id).config_entry_id, self.entry.entry_id
                )

        devices = device_registry.async_entries_for_config_entry(
            device_registry.async_get(self.hass), self.entry.entry_id
        )
        devices_by_identifier = {
            identifier: device for device in devices for identifier in device.identifiers
        }
        appliance = devices_by_identifier[(DOMAIN, "test-appliance")]
        climate_zone = devices_by_identifier[(DOMAIN, "test-climate-zone")]
        hot_water_zone = devices_by_identifier[(DOMAIN, "test-hot-water-zone")]
        self.assertEqual(appliance.model, "Test Heat Pump")
        self.assertEqual(climate_zone.model, "Test Gateway")
        self.assertEqual(climate_zone.via_device_id, appliance.id)
        self.assertEqual(hot_water_zone.via_device_id, appliance.id)

    async def test_seasonal_efficiency_is_unitless(self) -> None:
        """Keep the original entity identity and report the cloud ratio unchanged."""
        unique_id = f"{DOMAIN}_test-appliance_consumptionData.seasonalEfficiencyElectric"
        entity_id = self.registry.async_get_entity_id("sensor", DOMAIN, unique_id)
        self.assertIsNotNone(entity_id)
        self.registry.async_update_entity(entity_id, disabled_by=None)
        await self.hass.config_entries.async_reload(self.entry.entry_id)
        await self.hass.async_block_till_done()

        state = self.hass.states.get(entity_id)
        self.assertEqual(state.state, "3.2")
        self.assertEqual(state.attributes["state_class"], "measurement")
        self.assertNotIn("unit_of_measurement", state.attributes)
        self.assertNotIn("device_class", state.attributes)
        self.assertEqual(self.registry.async_get(entity_id).unique_id, unique_id)

    async def test_diagnostics_exports_only_cached_aggregate_data(self) -> None:
        """Load diagnostics through Home Assistant and serialize its allowlisted fields."""
        integration = await async_get_integration(self.hass, DOMAIN)
        diagnostics = await integration.async_get_platform("diagnostics")
        export = await diagnostics.async_get_config_entry_diagnostics(self.hass, self.entry)

        self.assertEqual(
            export,
            {
                "integration_version": integration.manifest["version"],
                "last_update_success": True,
                "appliance_count": 1,
                "climate_zone_count": 1,
                "hot_water_zone_count": 1,
            },
        )
        serialized = json.dumps(export)
        for marker in (
            self.entry.title,
            self.entry.data["token"]["access_token"],
            "Test Home",
            "Test Climate Zone",
            "Test Hot Water Zone",
            "test-appliance",
            "test-climate-zone",
            "test-hot-water-zone",
            "synthetic-gateway-serial",
            "synthetic-consumption-key",
        ):
            self.assertNotIn(marker, serialized)
        self.api.async_get_dashboard.assert_awaited_once_with()
        self.api.async_get_appliance_technical_information.assert_awaited_once_with("test-appliance")
        self.api.async_get_daily_consumption.assert_awaited_once_with("test-appliance", ANY)

        self.api.async_get_dashboard.side_effect = cloud_response_error(503)
        coordinator = self.hass.data[DOMAIN][self.entry.entry_id]["coordinator"]
        for _ in range(2):
            await coordinator.async_refresh()
            self.assertEqual(
                await diagnostics.async_get_config_entry_diagnostics(self.hass, self.entry),
                export,
            )
        with self.assertLogs(f"custom_components.{DOMAIN}.coordinator", "ERROR"):
            await coordinator.async_refresh()

        self.assertEqual(
            await diagnostics.async_get_config_entry_diagnostics(self.hass, self.entry),
            {**export, "last_update_success": False},
        )
        self.assertEqual(self.api.async_get_dashboard.await_count, 4)

    async def test_thermostat_availability_during_outage(self) -> None:
        """Keep two cached readings, go unavailable, then publish a fresh temperature."""
        coordinator = self.hass.data[DOMAIN][self.entry.entry_id]["coordinator"]
        entity_id = self.registry.async_get_entity_id(
            "climate", DOMAIN, f"{DOMAIN}_test-climate-zone"
        )
        self.api.async_get_dashboard.side_effect = TimeoutError(CLOUD_ERROR_MARKER)
        for _ in range(2):
            await coordinator.async_refresh()
            state = self.hass.states.get(entity_id)
            self.assertEqual(state.state, "auto")
            self.assertEqual(state.attributes[ATTR_CURRENT_TEMPERATURE], 19.5)

        with self.assertLogs(f"custom_components.{DOMAIN}.coordinator", "ERROR") as logs:
            await coordinator.async_refresh()
        self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))
        self.assertEqual(self.hass.states.get(entity_id).state, STATE_UNAVAILABLE)

        dashboard = load_fixture("dashboard.json")
        dashboard["appliances"][0]["climateZones"][0]["roomTemperature"] = 21.0
        self.api.async_get_dashboard.side_effect = None
        self.api.async_get_dashboard.return_value = dashboard
        await coordinator.async_refresh()
        state = self.hass.states.get(entity_id)
        self.assertEqual(state.state, "auto")
        self.assertEqual(state.attributes[ATTR_CURRENT_TEMPERATURE], 21.0)

    async def test_dashboard_temporarily_omits_registered_entities(self) -> None:
        """Keep loaded entities readable while a zone or its appliance is missing."""
        coordinator = self.hass.data[DOMAIN][self.entry.entry_id]["coordinator"]
        entity_id = self.registry.async_get_entity_id(
            "climate", DOMAIN, f"{DOMAIN}_test-climate-zone"
        )
        device = coordinator.get_device_info("test-climate-zone")
        dashboard = load_fixture("dashboard.json")
        dashboard["appliances"][0]["climateZones"] = []
        self.api.async_get_dashboard.return_value = dashboard
        await coordinator.async_refresh()
        self.assertIs(coordinator.get_device_info("test-climate-zone"), device)
        self.assertEqual(self.hass.states.get(entity_id).attributes[ATTR_CURRENT_TEMPERATURE], 19.5)

        dashboard["appliances"] = []
        await coordinator.async_refresh()
        self.assertEqual(coordinator.get_by_id("test-appliance")["waterPressure"], 1.6)
        self.assertEqual(self.hass.states.get(entity_id).state, "auto")

        restored = load_fixture("dashboard.json")
        restored["appliances"][0]["climateZones"][0]["roomTemperature"] = 21.0
        self.api.async_get_dashboard.return_value = restored
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(entity_id).attributes[ATTR_CURRENT_TEMPERATURE], 21.0)
        self.api.async_get_daily_consumption.assert_awaited_once()

    async def test_config_entry_reload_and_unload(self) -> None:
        """Reload with a fresh API client, then leave restored states on unload."""
        hass = self.hass
        entry_id = self.entry.entry_id
        initial_states = {
            state.entity_id: state.state
            for state in hass.states.async_all()
            if (registered := self.registry.async_get(state.entity_id))
            and registered.config_entry_id == entry_id
        }
        self.assertTrue(initial_states)

        reloaded_api = mock_remeha_api()
        self.api_factory.return_value = reloaded_api
        self.assertTrue(await hass.config_entries.async_reload(entry_id))
        await hass.async_block_till_done()

        self.assertEqual(self.entry.state, ConfigEntryState.LOADED)
        reloaded_api.async_get_dashboard.assert_awaited_once_with()
        self.api.async_get_dashboard.assert_awaited_once_with()
        for entity_id, expected_state in initial_states.items():
            with self.subTest(reloaded_entity=entity_id):
                state = hass.states.get(entity_id)
                self.assertIsNotNone(state)
                self.assertEqual(state.state, expected_state)

        self.assertTrue(await hass.config_entries.async_unload(entry_id))
        await hass.async_block_till_done()

        self.assertEqual(self.entry.state, ConfigEntryState.NOT_LOADED)
        self.assertNotIn(entry_id, hass.data[DOMAIN])
        for entity_id in initial_states:
            with self.subTest(unloaded_entity=entity_id):
                state = hass.states.get(entity_id)
                self.assertIsNotNone(state)
                self.assertEqual(state.state, STATE_UNAVAILABLE)
                self.assertTrue(state.attributes.get("restored"))
                self.assertIsNotNone(self.registry.async_get(entity_id))
