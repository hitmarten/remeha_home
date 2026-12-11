"""Load the integration in Home Assistant with a simulated appliance."""

from inspect import signature
from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from homeassistant import bootstrap, loader
from homeassistant.components.climate.const import ATTR_CURRENT_TEMPERATURE
from homeassistant.config_entries import SOURCE_USER, ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_TEMPERATURE, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry, entity_registry

from custom_components.remeha_home_hitmarten.const import DOMAIN
from remeha_fixtures import mock_remeha_api


class ConfigEntryTest(IsolatedAsyncioTestCase):
    """Exercise the config entry lifecycle through Home Assistant."""

    async def asyncSetUp(self) -> None:
        """Load the integration in an isolated Home Assistant instance."""
        config_dir = self.enterContext(TemporaryDirectory())
        hass = HomeAssistant(config_dir)
        self.hass = hass
        self.addAsyncCleanup(hass.async_stop, force=True)
        hass.config.skip_pip = True
        loader.async_setup(hass)
        self.assertIs(await bootstrap.async_from_config_dict({}, hass), hass)

        entry_kwargs = {}
        if "subentries_data" in signature(ConfigEntry).parameters:
            entry_kwargs["subentries_data"] = None
        self.entry = ConfigEntry(
            domain=DOMAIN,
            title="Test Remeha Home",
            data={"auth_implementation": DOMAIN, "token": {}},
            options={},
            source=SOURCE_USER,
            unique_id=DOMAIN,
            version=1,
            minor_version=1,
            discovery_keys=MappingProxyType({}),
            **entry_kwargs,
        )
        self.api = mock_remeha_api()
        # OAuth's HTTP session is unused, and the test container has no multicast network.
        self.enterContext(
            patch(f"custom_components.{DOMAIN}.async_get_clientsession", autospec=True)
        )
        self.api_factory = self.enterContext(
            patch(f"custom_components.{DOMAIN}.RemehaHomeAPI", return_value=self.api)
        )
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
        self.assertEqual(hot_water_zone.via_device_id, appliance.id)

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
