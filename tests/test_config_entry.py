"""Load the integration in Home Assistant with a simulated appliance."""

from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from homeassistant import bootstrap, loader
from homeassistant.config_entries import SOURCE_USER, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry

from custom_components.remeha_home_hitmarten.const import DOMAIN
from remeha_fixtures import mock_remeha_api


class ConfigEntryTest(IsolatedAsyncioTestCase):
    """Check that Home Assistant registers entities for an installed integration."""

    async def test_config_entry_registers_entities(self) -> None:
        """Load a climate zone, appliance sensors and hot water zone."""
        api = mock_remeha_api()
        config_dir = self.enterContext(TemporaryDirectory())
        hass = HomeAssistant(config_dir)
        self.addAsyncCleanup(hass.async_stop, force=True)
        hass.config.skip_pip = True
        loader.async_setup(hass)
        self.assertIs(await bootstrap.async_from_config_dict({}, hass), hass)

        entry = ConfigEntry(
            domain=DOMAIN,
            title="Test Remeha Home",
            data={"auth_implementation": DOMAIN, "token": {}},
            options={},
            source=SOURCE_USER,
            unique_id=DOMAIN,
            version=1,
            minor_version=1,
            discovery_keys=MappingProxyType({}),
        )
        with patch(f"custom_components.{DOMAIN}.RemehaHomeAPI", return_value=api):
            await hass.config_entries.async_add(entry)
            await hass.async_block_till_done()

        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        api.async_get_dashboard.assert_awaited_once_with()
        registry = entity_registry.async_get(hass)
        expected_entities = (
            ("climate", "test-climate-zone", "auto"),
            ("switch", "test-climate-zone_firePlaceModeActive", "off"),
            ("sensor", "test-appliance_waterPressure", "1.6"),
            ("sensor", "test-hot-water-zone_dhwTemperature", "51.0"),
        )
        for platform, unique_id, expected_state in expected_entities:
            with self.subTest(platform=platform, unique_id=unique_id):
                entity_id = registry.async_get_entity_id(
                    platform, DOMAIN, f"{DOMAIN}_{unique_id}"
                )
                self.assertIsNotNone(entity_id)
                state = hass.states.get(entity_id)
                self.assertIsNotNone(state)
                self.assertEqual(state.state, expected_state)

        for unique_id in (
            "test-climate-zone_activeComfortDemand",
            "test-hot-water-zone_dhwStatus",
        ):
            with self.subTest(binary_sensor=unique_id):
                entity_id = registry.async_get_entity_id(
                    "binary_sensor", DOMAIN, f"{DOMAIN}_{unique_id}"
                )
                self.assertIsNotNone(entity_id)
                self.assertEqual(registry.async_get(entity_id).config_entry_id, entry.entry_id)
