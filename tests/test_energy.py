"""Verify per-source energy devices, gas volume sensors, and read-only history."""

from copy import deepcopy
from datetime import date, datetime, timedelta
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from aiohttp import ContentTypeError
from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.storage import Store

from custom_components.remeha_home_hitmarten.const import (
    DOMAIN,
    SERVICE_GET_ENERGY_HISTORY,
)
from custom_components.remeha_home_hitmarten.energy import (
    ProducerIdResolver,
    build_energy_history,
    completed_day_limit,
    gas_volume_m3,
    valid_calorific_value,
)
from remeha_fixtures import (
    CLOUD_ERROR_MARKER,
    HomeAssistantTestCase,
    cloud_response_error,
    load_fixture,
    make_config_entry,
)

APPLIANCE_ID = "test-appliance"


def _devices_by_identifier(hass, entry_id: str) -> dict:
    """List a config entry's devices without deprecated registry helpers."""
    devices = device_registry.async_entries_for_config_entry(
        device_registry.async_get(hass), entry_id
    )
    return {ident: dev for dev in devices for ident in dev.identifiers}


class ProducerIdResolverTest(TestCase):
    """Check deterministic, persistent heat-source identifiers."""

    def test_distinct_instances_keep_instance_ids(self) -> None:
        """Separate instances use simple appliance_instance identifiers."""
        pump = {
            "instanceWithinDevice": 1,
            "producerType": "HeatPumpAirSource",
            "energyType": "Electric",
        }
        boiler = {
            "instanceWithinDevice": 2,
            "producerType": "GasBoiler",
            "energyType": "NaturalGas",
        }
        resolver = ProducerIdResolver()
        resolved, changed, skipped = resolver.resolve(APPLIANCE_ID, [pump, boiler])
        self.assertTrue(changed)
        self.assertFalse(skipped)
        self.assertEqual(
            {item["producerType"]: sid for item, sid in resolved},
            {
                "HeatPumpAirSource": f"{APPLIANCE_ID}_1",
                "GasBoiler": f"{APPLIANCE_ID}_2",
            },
        )

    def test_colliding_instances_are_order_independent_and_persistent(self) -> None:
        """Identical instance numbers yield stable IDs regardless of list order."""
        pump = {
            "instanceWithinDevice": 1,
            "producerType": "HeatPumpAirSource",
            "energyType": "Electric",
        }
        boiler = {
            "instanceWithinDevice": 1,
            "producerType": "GasBoiler",
            "energyType": "NaturalGas",
        }
        results = []
        for order in ([pump, boiler], [boiler, pump]):
            resolver = ProducerIdResolver()
            resolved, _, _ = resolver.resolve(APPLIANCE_ID, order)
            results.append({item["producerType"]: sid for item, sid in resolved})
        self.assertEqual(results[0], results[1])
        self.assertEqual(
            results[0],
            {
                "HeatPumpAirSource": f"{APPLIANCE_ID}_1",
                "GasBoiler": f"{APPLIANCE_ID}_1_GasBoiler",
            },
        )

        # Temporarily missing heat pump keeps the boiler's assigned ID intact.
        resolver = ProducerIdResolver()
        resolver.resolve(APPLIANCE_ID, [pump, boiler])
        partial, changed, _ = resolver.resolve(APPLIANCE_ID, [boiler])
        self.assertFalse(changed)
        self.assertEqual(partial, [(boiler, f"{APPLIANCE_ID}_1_GasBoiler")])

        restored = ProducerIdResolver(resolver.snapshot())
        resolved_after, _, _ = restored.resolve(APPLIANCE_ID, [boiler, pump])
        self.assertEqual(
            {item["producerType"]: sid for item, sid in resolved_after},
            results[0],
        )

    def test_heat_pump_appliance_reserves_base_id_for_electric(self) -> None:
        """Non-electric peers seen first on a heat-pump appliance do not claim base ID."""
        boiler = {
            "instanceWithinDevice": 1,
            "producerType": "GasBoiler",
            "energyType": "NaturalGas",
        }
        solar = {
            "instanceWithinDevice": 1,
            "producerType": "SolarThermal",
            "energyType": "Solar",
        }
        pump = {
            "instanceWithinDevice": 1,
            "producerType": "HeatPumpAirSource",
            "energyType": "Electric",
        }
        resolver = ProducerIdResolver()
        first, _, _ = resolver.resolve(
            APPLIANCE_ID, [boiler, solar], appliance_type="HeatPump"
        )
        self.assertEqual(
            {item["producerType"]: sid for item, sid in first},
            {
                "GasBoiler": f"{APPLIANCE_ID}_1_GasBoiler",
                "SolarThermal": f"{APPLIANCE_ID}_1_SolarThermal",
            },
        )
        second, _, _ = resolver.resolve(
            APPLIANCE_ID, [boiler, solar, pump], appliance_type="HeatPump"
        )
        self.assertEqual(
            {item["producerType"]: sid for item, sid in second},
            {
                "HeatPumpAirSource": f"{APPLIANCE_ID}_1",
                "GasBoiler": f"{APPLIANCE_ID}_1_GasBoiler",
                "SolarThermal": f"{APPLIANCE_ID}_1_SolarThermal",
            },
        )

    def test_standalone_boiler_keeps_base_id(self) -> None:
        """A non-hybrid boiler gets the unsuffixed instance ID."""
        boiler = {
            "instanceWithinDevice": 1,
            "producerType": "GasBoiler",
            "energyType": "NaturalGas",
        }
        resolver = ProducerIdResolver()
        resolved, _, _ = resolver.resolve(APPLIANCE_ID, [boiler], appliance_type="Boiler")
        self.assertEqual(resolved, [(boiler, f"{APPLIANCE_ID}_1")])

    def test_indistinguishable_duplicates_and_bad_instances_are_skipped(self) -> None:
        """Skip entries that cannot be distinguished rather than merging meters."""
        pump = {
            "instanceWithinDevice": 1,
            "producerType": "HeatPumpAirSource",
            "energyType": "Electric",
        }
        resolver = ProducerIdResolver()
        with self.assertLogs(
            f"custom_components.{DOMAIN}.energy", "WARNING"
        ) as logs:
            resolved, changed, skipped = resolver.resolve(
                APPLIANCE_ID,
                [
                    pump,
                    dict(pump),
                    {"instanceWithinDevice": True, "energyType": "Electric"},
                    {"producerType": "GasBoiler", "energyType": "NaturalGas"},
                ],
            )
        self.assertEqual(resolved, [])
        self.assertFalse(changed)
        self.assertTrue(skipped)
        self.assertIn("duplicate indistinguishable", "\n".join(logs.output))


class GasVolumeAndHistoryHelperTest(TestCase):
    """Verify calorific validation, day cutoffs, missing days, and paired COP."""

    def test_gas_volume_validation(self) -> None:
        """Convert kWh to m³ only when the factor is valid and division stays finite."""
        self.assertEqual(valid_calorific_value(10.0), 10.0)
        self.assertEqual(gas_volume_m3(5.0, 10.0), 0.5)
        self.assertEqual(gas_volume_m3(4.0, 10.8134), 0.37)
        self.assertIsNone(gas_volume_m3(10.0, 1e-320))
        for bad in (None, 0, 0.0, -9.8, True, False, "10.0", float("nan"), float("inf")):
            with self.subTest(factor=bad):
                self.assertIsNone(valid_calorific_value(bad))
                self.assertIsNone(gas_volume_m3(4.0, bad))
        for bad_kwh in (None, -1.0, True, float("nan")):
            with self.subTest(kwh=bad_kwh):
                self.assertIsNone(gas_volume_m3(bad_kwh, 10.0))

    def test_completed_day_cutoff(self) -> None:
        """Yesterday counts as complete starting at 06:00 local time."""
        tz = ZoneInfo("Europe/Amsterdam")
        self.assertEqual(
            completed_day_limit(datetime(2026, 1, 10, 5, 59, tzinfo=tz), 6),
            date(2026, 1, 8),
        )
        self.assertEqual(
            completed_day_limit(datetime(2026, 1, 10, 6, 0, tzinfo=tz), 6),
            date(2026, 1, 9),
        )

    def test_history_missing_days_and_weighted_paired_cop(self) -> None:
        """Compute indicative COP only from paired Electric totals, excluding gas."""
        records = [
            {
                "timeStamp": "2026-01-01T12:00:00+00:00",
                "isDataReported": True,
                "heatingEnergyConsumed": 10.0,
                "heatingEnergyDelivered": 30.0,
                "producerPerformanceStatistics": {
                    "producers": [
                        {
                            "instanceWithinDevice": 1,
                            "producerType": "HeatPumpAirSource",
                            "energyType": "Electric",
                            "energyConsumptionCH": 10.0,
                            "energyProductionCH": 30.0,
                            "energyConsumptionTotal": 10.0,
                            "energyProductionTotal": 30.0,
                        },
                        {
                            "instanceWithinDevice": 1,
                            "producerType": "GasBoiler",
                            "energyType": "NaturalGas",
                            "energyConsumptionCH": 5.0,
                            "energyConsumptionDHW": 1.0,
                            "energyConsumptionTotal": 6.0,
                        },
                    ]
                },
            },
            # Day 2 is missing entirely.
            # Day 3 is unreported.
            {
                "timeStamp": "2026-01-03T12:00:00+00:00",
                "isDataReported": False,
                "heatingEnergyConsumed": 99.0,
            },
            # Day 4 has consumption without delivered heat: must not dilute COP.
            {
                "timeStamp": "2026-01-04T12:00:00+00:00",
                "isDataReported": True,
                "heatingEnergyConsumed": 10.0,
                "producerPerformanceStatistics": {
                    "producers": [
                        {
                            "instanceWithinDevice": 1,
                            "producerType": "HeatPumpAirSource",
                            "energyType": "Electric",
                            "energyConsumptionCH": 10.0,
                            "energyProductionCH": None,
                            "energyConsumptionTotal": 0.0,
                            "energyProductionTotal": 5.0,
                        }
                    ]
                },
            },
            # Day 5 pairs 20 consumed with 100 delivered (COP 5.0).
            # Weighted paired COP over days 1 & 5: (30 + 100) / (10 + 20) = 4.33.
            {
                "timeStamp": "2026-01-05T12:00:00+00:00",
                "isDataReported": True,
                "heatingEnergyConsumed": 20.0,
                "heatingEnergyDelivered": 100.0,
                "producerPerformanceStatistics": {
                    "producers": [
                        {
                            "instanceWithinDevice": 1,
                            "producerType": "HeatPumpAirSource",
                            "energyType": "Electric",
                            "energyConsumptionCH": 20.0,
                            "energyProductionCH": 100.0,
                            "energyConsumptionTotal": 20.0,
                            "energyProductionTotal": 100.0,
                        }
                    ]
                },
            },
        ]
        result = build_energy_history(
            records,
            APPLIANCE_ID,
            date(2026, 1, 1),
            date(2026, 1, 5),
            requested_end_date=date(2026, 1, 5),
            device_id="ha-device-1",
            calorific_value=10.0,
        )
        self.assertFalse(result["complete"])
        self.assertEqual(result["missing_days"], ["2026-01-02", "2026-01-03"])
        self.assertEqual(result["skipped_duplicate_days"], [])
        self.assertTrue(result["estimates"])
        self.assertEqual(len(result["days"]), 3)
        self.assertEqual(result["totals"]["appliance_heating_consumed_kwh"], 40.0)
        self.assertEqual(result["totals"]["indicative_heating_cop"], 4.33)
        self.assertEqual(result["totals"]["indicative_total_cop"], 4.33)

        pump_total = result["totals"]["sources"][f"{APPLIANCE_ID}_1"]
        self.assertEqual(pump_total["heating_consumed_kwh"], 40.0)
        self.assertEqual(pump_total["heating_delivered_kwh"], 130.0)
        self.assertEqual(pump_total["indicative_heating_cop"], 4.33)
        self.assertEqual(pump_total["indicative_total_cop"], 4.33)

        boiler_total = result["totals"]["sources"][f"{APPLIANCE_ID}_1_GasBoiler"]
        self.assertEqual(boiler_total["heating_consumed_kwh"], 5.0)
        self.assertEqual(boiler_total["gas_heating_volume_m3"], 0.5)
        self.assertEqual(boiler_total["gas_total_volume_m3"], 0.6)
        self.assertNotIn("indicative_heating_cop", boiler_total)

    def test_history_duplicate_dates_and_duplicate_producers_log_once(self) -> None:
        """Keep first duplicate date record and warn once across skipped-duplicate days."""
        dup_pump = {
            "instanceWithinDevice": 1,
            "producerType": "HeatPumpAirSource",
            "energyType": "Electric",
            "energyConsumptionCH": 2.0,
        }
        records = [
            {
                "timeStamp": "2026-01-01T08:00:00+00:00",
                "heatingEnergyConsumed": 5.0,
                "producerPerformanceStatistics": {"producers": [dup_pump, dict(dup_pump)]},
            },
            {
                "timeStamp": "2026-01-01T18:00:00+00:00",
                "heatingEnergyConsumed": 99.0,
            },
            {
                "timeStamp": "2026-01-02T12:00:00+00:00",
                "heatingEnergyConsumed": 6.0,
                "producerPerformanceStatistics": {"producers": [dup_pump, dict(dup_pump)]},
            },
        ]
        with self.assertLogs(f"custom_components.{DOMAIN}.energy", "WARNING") as logs:
            result = build_energy_history(
                records,
                APPLIANCE_ID,
                date(2026, 1, 1),
                date(2026, 1, 2),
                requested_end_date=date(2026, 1, 2),
                device_id="ha-device-1",
            )
        self.assertEqual(result["days"][0]["appliance_heating_consumed_kwh"], 5.0)
        self.assertEqual(result["skipped_duplicate_days"], ["2026-01-01", "2026-01-02"])
        self.assertEqual(
            sum("Skipped duplicate indistinguishable" in msg for msg in logs.output), 1
        )
        self.assertEqual(
            sum("Ignoring duplicate daily energy history" in msg for msg in logs.output), 1
        )

    def test_history_gas_only_has_no_cop(self) -> None:
        """Gas-only appliances leave indicative COP empty."""
        records = [
            {
                "timeStamp": "2026-01-01T12:00:00+00:00",
                "heatingEnergyConsumed": 10.0,
                "producerPerformanceStatistics": {
                    "producers": [
                        {
                            "instanceWithinDevice": 1,
                            "producerType": "GasBoiler",
                            "energyType": "NaturalGas",
                            "energyConsumptionCH": 10.0,
                        }
                    ]
                },
            }
        ]
        result = build_energy_history(
            records,
            APPLIANCE_ID,
            date(2026, 1, 1),
            date(2026, 1, 1),
            requested_end_date=date(2026, 1, 1),
            device_id="ha-device-1",
            calorific_value=10.0,
        )
        self.assertIsNone(result["totals"]["indicative_heating_cop"])
        self.assertIsNone(result["totals"]["indicative_total_cop"])


class PerSourceEnergyIntegrationTest(HomeAssistantTestCase):
    """Exercise producer devices, gas volume sensors, persistence, and history action."""

    async def asyncSetUp(self) -> None:
        """Use a fixed clock and a hybrid dashboard with a valid gas factor."""
        await super().asyncSetUp()
        self.clock = self.enterContext(
            patch(
                f"custom_components.{DOMAIN}.coordinator.monotonic",
                return_value=0,
            )
        )
        self.now_patch = self.enterContext(
            patch(f"custom_components.{DOMAIN}.coordinator.dt_util")
        )
        self.now_patch.now.return_value = datetime(
            2026, 1, 10, 12, 0, tzinfo=ZoneInfo("Europe/Amsterdam")
        )
        self.dashboard = load_fixture("dashboard.json")
        self.dashboard["appliances"][0]["applianceType"] = "HeatPump"
        self.dashboard["appliances"][0]["gasCalorificValue"] = 10.0
        self.api.async_get_dashboard.return_value = self.dashboard
        self.hybrid = load_fixture("hybrid_consumption.json")
        self.hybrid["data"][0]["timeStamp"] = "2026-01-10T10:00:00+00:00"
        self.api.async_get_daily_consumption.return_value = self.hybrid

    async def _setup_entry(self):
        entry = make_config_entry("Test Home", minor_version=2)
        await self.hass.config_entries.async_add(entry)
        await self.hass.async_block_till_done()
        self.assertEqual(entry.state, ConfigEntryState.LOADED)
        return entry

    async def test_hybrid_devices_reload_persistence_and_remove(self) -> None:
        """Persist IDs across reordered/missing reloads and clean up on removal."""
        entry = await self._setup_entry()
        by_id = _devices_by_identifier(self.hass, entry.entry_id)
        appliance = by_id[(DOMAIN, APPLIANCE_ID)]
        pump = by_id[(DOMAIN, f"{APPLIANCE_ID}_1")]
        boiler = by_id[(DOMAIN, f"{APPLIANCE_ID}_1_GasBoiler")]
        self.assertEqual(pump.via_device_id, appliance.id)
        self.assertEqual(boiler.via_device_id, appliance.id)
        self.assertEqual(pump.name, "Heat Pump")
        self.assertEqual(boiler.name, "Gas Boiler")

        ent_reg = entity_registry.async_get(self.hass)
        pump_ch = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_energyConsumptionCH"
        )
        pump_prod = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_energyProductionCH"
        )
        pump_eff = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_seasonalEfficiency"
        )
        boiler_kwh = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_energyConsumptionCH"
        )
        boiler_m3 = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_gasVolumeCH"
        )
        boiler_dhw_m3 = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_gasVolumeDHW"
        )
        boiler_tot_m3 = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_gasVolumeTotal"
        )
        self.assertNotEqual(boiler_kwh, boiler_m3)

        self.assertEqual(self.hass.states.get(pump_ch).state, "8.0")
        self.assertEqual(self.hass.states.get(pump_prod).state, "32.0")
        eff_state = self.hass.states.get(pump_eff)
        self.assertEqual(eff_state.state, "3.4")
        self.assertNotIn("unit_of_measurement", eff_state.attributes)

        kwh_state = self.hass.states.get(boiler_kwh)
        self.assertEqual(kwh_state.state, "4.0")
        self.assertEqual(
            kwh_state.attributes["unit_of_measurement"], UnitOfEnergy.KILO_WATT_HOUR
        )
        self.assertEqual(kwh_state.attributes["device_class"], SensorDeviceClass.ENERGY)
        self.assertEqual(
            kwh_state.attributes["state_class"], SensorStateClass.TOTAL_INCREASING
        )

        m3_state = self.hass.states.get(boiler_m3)
        self.assertEqual(m3_state.state, "0.4")
        self.assertEqual(
            m3_state.attributes["unit_of_measurement"], UnitOfVolume.CUBIC_METERS
        )
        self.assertEqual(m3_state.attributes["device_class"], SensorDeviceClass.GAS)
        self.assertEqual(
            m3_state.attributes["state_class"], SensorStateClass.TOTAL_INCREASING
        )
        self.assertEqual(self.hass.states.get(boiler_dhw_m3).state, "0.2")
        self.assertEqual(self.hass.states.get(boiler_tot_m3).state, "0.6")

        # Existing appliance energy sensor identity and unit remain preserved.
        appliance_ch = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_consumptionData.heatingEnergyConsumed"
        )
        self.assertIsNotNone(appliance_ch)
        ent_reg.async_update_entity(appliance_ch, disabled_by=None)

        # Reload with reordered producers; IDs and device count stay identical.
        reordered = deepcopy(self.hybrid)
        reordered["data"][0]["producerPerformanceStatistics"]["producers"].reverse()
        self.api.async_get_daily_consumption.return_value = reordered
        await self.hass.config_entries.async_reload(entry.entry_id)
        await self.hass.async_block_till_done()
        app_state = self.hass.states.get(appliance_ch)
        self.assertEqual(app_state.state, "12.0")
        self.assertEqual(
            app_state.attributes["unit_of_measurement"], UnitOfEnergy.KILO_WATT_HOUR
        )
        self.assertEqual(len(_devices_by_identifier(self.hass, entry.entry_id)), len(by_id))

        # Reload with boiler omitted: history action still accepts the persisted boiler device.
        only_pump = deepcopy(self.hybrid)
        only_pump["data"][0]["producerPerformanceStatistics"]["producers"] = [
            self.hybrid["data"][0]["producerPerformanceStatistics"]["producers"][0]
        ]
        self.api.async_get_daily_consumption.return_value = only_pump
        await self.hass.config_entries.async_reload(entry.entry_id)
        await self.hass.async_block_till_done()
        history_record = deepcopy(self.hybrid)
        history_record["data"][0]["timeStamp"] = "2026-01-09T12:00:00+00:00"
        self.api.async_get_daily_consumption_range.return_value = history_record
        history_resp = await self.hass.services.async_call(
            DOMAIN,
            SERVICE_GET_ENERGY_HISTORY,
            {"device_id": boiler.id, "start_date": "2026-01-09"},
            blocking=True,
            return_response=True,
        )
        self.assertTrue(history_resp["complete"])

        # Persisted IDs use the dot-delimited integration storage key and are removed on delete.
        store = Store(self.hass, 1, f"{DOMAIN}.producer_ids_{entry.entry_id}", atomic_writes=True)
        saved = await store.async_load()
        self.assertEqual(
            saved[APPLIANCE_ID]["1:GasBoiler:NaturalGas"],
            f"{APPLIANCE_ID}_1_GasBoiler",
        )
        await self.hass.config_entries.async_remove(entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertIsNone(await store.async_load())

    async def test_failed_producer_id_save_retries_next_poll(self) -> None:
        """A transient save failure must be retried on the following refresh."""
        entry = await self._setup_entry()
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        coordinator._persisted_producer_ids = {}
        attempts = []

        async def _flaky_save(assignments):
            attempts.append(assignments)
            return len(attempts) >= 2

        coordinator.on_producer_ids_changed = _flaky_save
        self.clock.return_value += 900
        await coordinator.async_refresh()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(coordinator._persisted_producer_ids, {})

        self.clock.return_value += 900
        await coordinator.async_refresh()
        self.assertEqual(len(attempts), 2)
        self.assertIn(APPLIANCE_ID, coordinator._persisted_producer_ids)

    async def test_gas_factor_transitions_and_missing_source(self) -> None:
        """Keep day factor stable across invalid/changed values and preserve dropped sources."""
        self.dashboard["appliances"][0]["gasCalorificValue"] = 0
        entry = await self._setup_entry()
        ent_reg = entity_registry.async_get(self.hass)
        boiler_kwh = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_energyConsumptionCH"
        )
        self.assertIsNotNone(boiler_kwh)
        self.assertIsNone(
            ent_reg.async_get_entity_id(
                "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_gasVolumeCH"
            )
        )

        # Temporarily omit boiler while factor becomes valid; last reading stays intact.
        self.dashboard["appliances"][0]["gasCalorificValue"] = 10.0
        missing_boiler = deepcopy(self.hybrid)
        missing_boiler["data"][0]["producerPerformanceStatistics"]["producers"] = [
            self.hybrid["data"][0]["producerPerformanceStatistics"]["producers"][0]
        ]
        self.api.async_get_daily_consumption.return_value = missing_boiler
        self.clock.return_value += 900
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(boiler_kwh).state, "4.0")

        # Boiler returns with factor 10.0 -> gasVolumeCH created dynamically at 0.4 m³.
        self.api.async_get_daily_consumption.return_value = self.hybrid
        self.clock.return_value += 900
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        boiler_m3 = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_gasVolumeCH"
        )
        self.assertEqual(self.hass.states.get(boiler_m3).state, "0.4")

        # Factor turns invalid and later changes mid-day: day stays locked at 10.0.
        updated = deepcopy(self.hybrid)
        updated["data"][0]["producerPerformanceStatistics"]["producers"][1][
            "energyConsumptionCH"
        ] = 6.0
        self.api.async_get_daily_consumption.return_value = updated
        for new_factor in (None, 12.0):
            self.dashboard["appliances"][0]["gasCalorificValue"] = new_factor
            self.clock.return_value += 900
            await coordinator.async_refresh()
            self.assertEqual(self.hass.states.get(boiler_kwh).state, "6.0")
            self.assertEqual(self.hass.states.get(boiler_m3).state, "0.6")

    async def test_same_type_peer_name_does_not_oscillate(self) -> None:
        """Keep numbered names when one of two identical heat-pump peers drops out."""
        second_pump = {
            "instanceWithinDevice": 2,
            "producerType": "HeatPumpAirSource",
            "energyType": "Electric",
            "energyConsumptionCH": 2.0,
        }
        two_pumps = deepcopy(self.hybrid)
        two_pumps["data"][0]["producerPerformanceStatistics"]["producers"] = [
            two_pumps["data"][0]["producerPerformanceStatistics"]["producers"][0],
            second_pump,
        ]
        self.api.async_get_daily_consumption.return_value = two_pumps
        entry = await self._setup_entry()
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        self.assertEqual(coordinator.producers[f"{APPLIANCE_ID}_1"]["name"], "Heat Pump 1")
        self.assertEqual(coordinator.producers[f"{APPLIANCE_ID}_2"]["name"], "Heat Pump 2")

        one_pump = deepcopy(two_pumps)
        one_pump["data"][0]["producerPerformanceStatistics"]["producers"] = [
            two_pumps["data"][0]["producerPerformanceStatistics"]["producers"][0]
        ]
        self.api.async_get_daily_consumption.return_value = one_pump
        self.clock.return_value += 900
        await coordinator.async_refresh()
        self.assertEqual(coordinator.producers[f"{APPLIANCE_ID}_1"]["name"], "Heat Pump 1")

    async def test_midnight_rollover_resets_sources_and_applies_new_factor(self) -> None:
        """Daily reset zeros kWh and m³ together, keeps efficiency, and switches factor."""
        entry = await self._setup_entry()
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        ent_reg = entity_registry.async_get(self.hass)
        pump_ch = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_energyConsumptionCH"
        )
        pump_eff = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_seasonalEfficiency"
        )
        boiler_kwh = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_energyConsumptionCH"
        )
        boiler_m3 = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_gasVolumeCH"
        )

        # Past midnight: yesterday updates, factor turns invalid for yesterday, new day uses 12.0.
        self.now_patch.now.return_value = datetime(
            2026, 1, 11, 0, 15, tzinfo=ZoneInfo("Europe/Amsterdam")
        )
        self.dashboard["appliances"][0]["gasCalorificValue"] = 12.0
        yesterday = deepcopy(self.hybrid)
        yesterday["data"][0]["heatingEnergyConsumed"] = 13.0
        yesterday["data"][0]["producerPerformanceStatistics"]["producers"][0][
            "energyConsumptionCH"
        ] = 9.0
        today = deepcopy(self.hybrid)
        today["data"][0]["timeStamp"] = "2026-01-11T00:05:00+00:00"
        today["data"][0]["heatingEnergyConsumed"] = 7.5
        today["data"][0]["producerPerformanceStatistics"]["producers"][0][
            "energyConsumptionCH"
        ] = 1.5
        today["data"][0]["producerPerformanceStatistics"]["producers"][1][
            "energyConsumptionCH"
        ] = 6.0

        async def _by_day(appliance_id, day):
            return today if day == date(2026, 1, 11) else yesterday

        self.api.async_get_daily_consumption.side_effect = _by_day

        # First observation waits 15 minutes for stability.
        self.clock.return_value += 900
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(pump_ch).state, "9.0")
        self.assertEqual(self.hass.states.get(boiler_m3).state, "0.4")

        # Missing gas factor on the next poll must NOT stall rollover.
        self.dashboard["appliances"][0]["gasCalorificValue"] = None
        self.clock.return_value += 900
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(pump_ch).state, "0.0")
        self.assertEqual(self.hass.states.get(boiler_kwh).state, "0.0")
        self.assertEqual(self.hass.states.get(boiler_m3).state, "0.0")
        self.assertEqual(self.hass.states.get(pump_eff).state, "3.4")

        # Next poll publishes today's buffered readings with today's 12.0 factor (6.0 / 12.0 = 0.5).
        calls_before = self.api.async_get_daily_consumption.await_count
        self.clock.return_value += 60
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(pump_ch).state, "1.5")
        self.assertEqual(self.hass.states.get(boiler_kwh).state, "6.0")
        self.assertEqual(self.hass.states.get(boiler_m3).state, "0.5")
        self.assertEqual(self.api.async_get_daily_consumption.await_count, calls_before)

    async def test_energy_history_action_bounds_errors_and_readonly(self) -> None:
        """Accept appliance or source devices, clamp dates, classify errors, and keep state."""
        entry = await self._setup_entry()
        by_id = _devices_by_identifier(self.hass, entry.entry_id)
        appliance_dev = by_id[(DOMAIN, APPLIANCE_ID)]
        pump_dev = by_id[(DOMAIN, f"{APPLIANCE_ID}_1")]
        zone_dev = by_id[(DOMAIN, "test-climate-zone")]

        history_record = deepcopy(self.hybrid)
        history_record["data"][0]["timeStamp"] = "2026-01-08T12:00:00+00:00"
        self.api.async_get_daily_consumption_range.return_value = history_record

        before_states = {
            state.entity_id: state.state for state in self.hass.states.async_all()
        }
        before_ids = self.hass.data[DOMAIN][entry.entry_id][
            "coordinator"
        ].producer_ids.snapshot()

        # Future end_date is clamped to yesterday (2026-01-09 at 12:00 local).
        response = await self.hass.services.async_call(
            DOMAIN,
            SERVICE_GET_ENERGY_HISTORY,
            {
                "device_id": pump_dev.id,
                "start_date": "2026-01-08",
                "end_date": "2026-01-20",
            },
            blocking=True,
            return_response=True,
        )
        self.assertEqual(response["end_date"], "2026-01-09")
        self.assertEqual(response["requested_end_date"], "2026-01-20")
        self.assertEqual(response["missing_days"], ["2026-01-09"])
        self.assertFalse(response["complete"])
        self.assertEqual(response["totals"]["indicative_heating_cop"], 4.0)
        self.api.async_get_daily_consumption_range.assert_awaited_once_with(
            APPLIANCE_ID, date(2026, 1, 8), date(2026, 1, 9)
        )

        # Omitted end_date before 06:00 uses day before yesterday (2026-01-08).
        self.now_patch.now.return_value = datetime(
            2026, 1, 10, 5, 59, tzinfo=ZoneInfo("Europe/Amsterdam")
        )
        omitted = await self.hass.services.async_call(
            DOMAIN,
            SERVICE_GET_ENERGY_HISTORY,
            {"device_id": appliance_dev.id, "start_date": "2026-01-08"},
            blocking=True,
            return_response=True,
        )
        self.assertEqual(omitted["end_date"], "2026-01-08")
        self.assertTrue(omitted["complete"])
        self.now_patch.now.return_value = datetime(
            2026, 1, 10, 12, 0, tzinfo=ZoneInfo("Europe/Amsterdam")
        )

        # States and stored producer IDs remain completely untouched.
        self.assertEqual(
            {state.entity_id: state.state for state in self.hass.states.async_all()},
            before_states,
        )
        self.assertEqual(
            self.hass.data[DOMAIN][entry.entry_id][
                "coordinator"
            ].producer_ids.snapshot(),
            before_ids,
        )

        # Foreign device, climate zone, and unknown device IDs are rejected.
        foreign = device_registry.async_get(self.hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={("other_domain", "foreign-device")},
        )
        for bad_id in (zone_dev.id, foreign.id, "does-not-exist"):
            with self.assertRaises(ServiceValidationError):
                await self.hass.services.async_call(
                    DOMAIN,
                    SERVICE_GET_ENERGY_HISTORY,
                    {"device_id": bad_id, "start_date": "2026-01-08"},
                    blocking=True,
                    return_response=True,
                )

        # Start date after last completed day vs start_date > end_date use distinct errors.
        with self.assertRaises(ServiceValidationError) as after_err:
            await self.hass.services.async_call(
                DOMAIN,
                SERVICE_GET_ENERGY_HISTORY,
                {"device_id": appliance_dev.id, "start_date": "2026-01-10"},
                blocking=True,
                return_response=True,
            )
        self.assertEqual(
            after_err.exception.translation_key, "energy_history_start_after_completed"
        )
        with self.assertRaises(ServiceValidationError) as order_err:
            await self.hass.services.async_call(
                DOMAIN,
                SERVICE_GET_ENERGY_HISTORY,
                {
                    "device_id": appliance_dev.id,
                    "start_date": "2026-01-05",
                    "end_date": "2026-01-03",
                },
                blocking=True,
                return_response=True,
            )
        self.assertEqual(order_err.exception.translation_key, "energy_history_invalid_range")

        # Range exceeding 366 inclusive days is rejected; exactly 366 is allowed.
        too_early = date(2026, 1, 9) - timedelta(days=366)
        with self.assertRaises(ServiceValidationError):
            await self.hass.services.async_call(
                DOMAIN,
                SERVICE_GET_ENERGY_HISTORY,
                {
                    "device_id": appliance_dev.id,
                    "start_date": too_early.isoformat(),
                    "end_date": "2026-01-09",
                },
                blocking=True,
                return_response=True,
            )

        exact_start = date(2026, 1, 9) - timedelta(days=365)
        exact = await self.hass.services.async_call(
            DOMAIN,
            SERVICE_GET_ENERGY_HISTORY,
            {
                "device_id": appliance_dev.id,
                "start_date": exact_start.isoformat(),
                "end_date": "2026-01-09",
            },
            blocking=True,
            return_response=True,
        )
        self.assertEqual(len(exact["days"]) + len(exact["missing_days"]), 366)

        # Non-JSON HTTP 200 is classified as decode failure rather than HTTP 200.
        base_err = cloud_response_error(200)
        self.api.async_get_daily_consumption_range.side_effect = ContentTypeError(
            base_err.request_info, (), status=200, message=CLOUD_ERROR_MARKER
        )
        with (
            self.assertLogs(f"custom_components.{DOMAIN}", "WARNING") as logs,
            self.assertRaises(HomeAssistantError),
        ):
            await self.hass.services.async_call(
                DOMAIN,
                SERVICE_GET_ENERGY_HISTORY,
                {"device_id": appliance_dev.id, "start_date": "2026-01-08"},
                blocking=True,
                return_response=True,
            )
        log_output = "\n".join(logs.output)
        self.assertIn("Could not decode energy history response as JSON", log_output)
        self.assertNotIn(CLOUD_ERROR_MARKER, log_output)

        # HTTP 503 redacts cloud details and appliance ID.
        self.api.async_get_daily_consumption_range.side_effect = cloud_response_error(503)
        with (
            self.assertLogs(f"custom_components.{DOMAIN}", "WARNING") as logs,
            self.assertRaises(HomeAssistantError),
        ):
            await self.hass.services.async_call(
                DOMAIN,
                SERVICE_GET_ENERGY_HISTORY,
                {"device_id": appliance_dev.id, "start_date": "2026-01-08"},
                blocking=True,
                return_response=True,
            )
        self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))
        self.assertNotIn(APPLIANCE_ID, "\n".join(logs.output))

        # HTTP 401 starts reauthentication without leaking cloud details or appliance ID.
        self.api.async_get_daily_consumption_range.side_effect = cloud_response_error(401)
        with (
            patch.object(entry, "async_start_reauth") as start_reauth,
            self.assertLogs(f"custom_components.{DOMAIN}", "WARNING") as logs,
            self.assertRaises(HomeAssistantError),
        ):
            await self.hass.services.async_call(
                DOMAIN,
                SERVICE_GET_ENERGY_HISTORY,
                {"device_id": appliance_dev.id, "start_date": "2026-01-08"},
                blocking=True,
                return_response=True,
            )
        start_reauth.assert_called_once_with(self.hass)
        log_output = "\n".join(logs.output)
        self.assertNotIn(CLOUD_ERROR_MARKER, log_output)
        self.assertNotIn(APPLIANCE_ID, log_output)

    async def test_missing_producer_stats_keeps_appliance_sensors(self) -> None:
        """An appliance record with no producer stats leaves existing sensors intact."""
        empty = {"data": [{"timeStamp": "2026-01-10T10:00:00+00:00", "heatingEnergyConsumed": 3.0}]}
        self.api.async_get_daily_consumption.return_value = empty
        entry = await self._setup_entry()
        ent_reg = entity_registry.async_get(self.hass)
        self.assertIsNone(
            ent_reg.async_get_entity_id(
                "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_energyConsumptionCH"
            )
        )
        appliance_ch = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_consumptionData.heatingEnergyConsumed"
        )
        ent_reg.async_update_entity(appliance_ch, disabled_by=None)
        await self.hass.config_entries.async_reload(entry.entry_id)
        await self.hass.async_block_till_done()
        self.assertEqual(self.hass.states.get(appliance_ch).state, "3.0")
