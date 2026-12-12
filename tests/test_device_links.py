"""Check device registration independently of appliance sensor setup."""

from copy import deepcopy
import logging
from unittest.mock import patch

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.helpers import device_registry, entity_registry

from custom_components.remeha_home_hitmarten.const import DOMAIN
from remeha_fixtures import HomeAssistantTestCase, cloud_response_error, make_config_entry


class DeviceLinkTest(HomeAssistantTestCase):
    """Exercise the real Home Assistant registries with synthetic devices."""

    async def test_failed_first_refresh_does_not_register_appliances(self) -> None:
        """A failure after preparing the first appliance must leave no orphan."""
        self.api.async_get_dashboard.return_value["appliances"].append(
            {"applianceId": "other-appliance"}
        )
        technical = self.api.async_get_appliance_technical_information
        technical.side_effect = [technical.return_value, cloud_response_error(503)]
        entry = make_config_entry("Test Home", minor_version=2)
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()

        self.assertEqual(entry.state, ConfigEntryState.SETUP_RETRY)
        devices = device_registry.async_entries_for_config_entry(
            device_registry.async_get(self.hass), entry.entry_id
        )
        self.assertFalse(devices)

    async def test_first_zone_registration_links_each_appliance(self) -> None:
        """Load just one entity per zone, before any appliance sensors can repair links."""
        appliances = self.api.async_get_dashboard.return_value["appliances"]
        second = deepcopy(appliances[0])
        second["applianceId"] = "other-appliance"
        second["climateZones"][0]["climateZoneId"] = "other-climate-zone"
        second["hotWaterZones"][0]["hotWaterZoneId"] = "other-hot-water-zone"
        appliances.append(second)

        entry = make_config_entry("Test Home", minor_version=2)
        with (
            patch(f"custom_components.{DOMAIN}.PLATFORMS", [Platform.BINARY_SENSOR]),
            self.assertLogs(level="DEBUG") as logs,
        ):
            await self.hass.config_entries.async_add(entry)
            await self.hass.async_block_till_done()

        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        devices = device_registry.async_entries_for_config_entry(
            device_registry.async_get(self.hass), entry.entry_id
        )
        self.assertEqual(len(devices), 6)
        by_id = {key: device for device in devices for key in device.identifiers}
        for prefix in ("test", "other"):
            appliance = by_id[DOMAIN, f"{prefix}-appliance"]
            for zone in ("climate", "hot-water"):
                device = by_id[DOMAIN, f"{prefix}-{zone}-zone"]
                self.assertEqual(device.via_device_id, appliance.id)
        for record in logs.records:
            if record.levelno >= logging.WARNING:
                self.assertNotIn("via_device", record.getMessage())
                self.assertNotIn("DeviceInfo", record.getMessage())

    async def test_upgrade_preserves_registry_and_repairs_missing_link(self) -> None:
        """Seed v0.1.9 devices and user-named entities before the first setup."""
        entry = make_config_entry(
            "Test Home", minor_version=1, disabled_by=ConfigEntryDisabler.USER
        )
        manager = self.hass.config_entries
        await manager.async_add(entry)
        devices = device_registry.async_get(self.hass)
        entities = entity_registry.async_get(self.hass)
        old_devices = {
            key: devices.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers={(DOMAIN, key)},
                name=key,
            )
            for key in ("test-appliance", "test-climate-zone", "test-hot-water-zone")
        }
        appliance_id = old_devices["test-appliance"].id
        devices.async_update_device(
            old_devices["test-hot-water-zone"].id, via_device_id=appliance_id
        )
        old_entities = []
        for platform, key, suffix in (
            ("climate", "test-climate-zone", ""),
            ("switch", "test-climate-zone", "_firePlaceModeActive"),
            ("sensor", "test-appliance", "_waterPressure"),
            ("sensor", "test-hot-water-zone", "_dhwTemperature"),
            ("binary_sensor", "test-hot-water-zone", "_dhwStatus"),
        ):
            entity = entities.async_get_or_create(
                platform,
                DOMAIN,
                f"{DOMAIN}_{key}{suffix}",
                config_entry=entry,
                device_id=old_devices[key].id,
            )
            renamed = entities.async_update_entity(
                entity.entity_id, new_entity_id=f"{platform}.custom_{len(old_entities)}"
            )
            old_entities.append(renamed)

        self.assertTrue(await manager.async_set_disabled_by(entry.entry_id, None))
        await self.hass.async_block_till_done()

        def registry_snapshot():
            """Check original identities and include newly created entities on reload."""
            self.assertEqual(entry.state, ConfigEntryState.LOADED)
            registered = device_registry.async_entries_for_config_entry(devices, entry.entry_id)
            self.assertEqual(len(registered), len(old_devices))
            for key, old in old_devices.items():
                current = devices.async_get(old.id)
                self.assertEqual(current.identifiers, {(DOMAIN, key)})
                if key != "test-appliance":
                    self.assertEqual(current.via_device_id, appliance_id)
            for old in old_entities:
                current = entities.async_get(old.entity_id)
                self.assertEqual(current.id, old.id)
                self.assertEqual(current.unique_id, old.unique_id)
                self.assertEqual(current.device_id, old.device_id)
                state = self.hass.states.get(old.entity_id)
                self.assertIsNotNone(state)
                self.assertFalse(state.attributes.get("restored"))
            return {
                (entity.id, entity.entity_id, entity.unique_id, entity.device_id)
                for entity in entity_registry.async_entries_for_config_entry(entities, entry.entry_id)
            }

        upgraded = registry_snapshot()
        self.assertTrue(await manager.async_reload(entry.entry_id))
        await self.hass.async_block_till_done()
        self.assertEqual(registry_snapshot(), upgraded)
