"""Verify per-source energy devices, gas volume sensors, and read-only history."""

from copy import deepcopy
from datetime import date, datetime, timedelta
from unittest import TestCase
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNKNOWN, UnitOfEnergy, UnitOfVolume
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
        resolved, changed = resolver.resolve(APPLIANCE_ID, [pump, boiler])
        self.assertTrue(changed)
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
            resolved, _ = resolver.resolve(APPLIANCE_ID, order)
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
        partial, changed = resolver.resolve(APPLIANCE_ID, [boiler])
        self.assertFalse(changed)
        self.assertEqual(partial, [(boiler, f"{APPLIANCE_ID}_1_GasBoiler")])

        restored = ProducerIdResolver(resolver.snapshot())
        resolved_after, _ = restored.resolve(APPLIANCE_ID, [boiler, pump])
        self.assertEqual(
            {item["producerType"]: sid for item, sid in resolved_after},
            results[0],
        )

    def test_heat_pump_appliance_reserves_base_id_for_heat_pump(self) -> None:
        """A boiler seen first on a hybrid heat pump does not claim the base ID."""
        boiler = {
            "instanceWithinDevice": 1,
            "producerType": "GasBoiler",
            "energyType": "NaturalGas",
        }
        pump = {
            "instanceWithinDevice": 1,
            "producerType": "HeatPumpAirSource",
            "energyType": "Electric",
        }
        resolver = ProducerIdResolver()
        first, _ = resolver.resolve(
            APPLIANCE_ID, [boiler], appliance_type="HeatPump"
        )
        self.assertEqual(first, [(boiler, f"{APPLIANCE_ID}_1_GasBoiler")])
        second, _ = resolver.resolve(
            APPLIANCE_ID, [boiler, pump], appliance_type="HeatPump"
        )
        self.assertEqual(
            {item["producerType"]: sid for item, sid in second},
            {
                "HeatPumpAirSource": f"{APPLIANCE_ID}_1",
                "GasBoiler": f"{APPLIANCE_ID}_1_GasBoiler",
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
        resolved, _ = resolver.resolve(APPLIANCE_ID, [boiler], appliance_type="Boiler")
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
            resolved, changed = resolver.resolve(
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
        self.assertIn("duplicate indistinguishable", "\n".join(logs.output))

    def test_resolve_readonly_does_not_mutate_assignments(self) -> None:
        """History lookups never persist newly seen producer IDs."""
        boiler = {
            "instanceWithinDevice": 2,
            "producerType": "GasBoiler",
            "energyType": "NaturalGas",
        }
        resolver = ProducerIdResolver()
        resolved = resolver.resolve_readonly(APPLIANCE_ID, [boiler])
        self.assertEqual(resolved, [(boiler, f"{APPLIANCE_ID}_2")])
        self.assertEqual(resolver.snapshot(), {})


class GasVolumeAndHistoryHelperTest(TestCase):
    """Verify calorific validation, day cutoffs, missing days, and paired COP."""

    def test_gas_volume_validation(self) -> None:
        """Convert kWh to m³ only when the conversion factor is strictly positive."""
        self.assertEqual(valid_calorific_value(10.0), 10.0)
        self.assertEqual(gas_volume_m3(5.0, 10.0), 0.5)
        self.assertEqual(gas_volume_m3(4.0, 10.8134), 0.37)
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
        self.assertTrue(result["estimates"])
        self.assertEqual(len(result["days"]), 3)
        self.assertEqual(result["totals"]["appliance_heating_consumed_kwh"], 40.0)
        self.assertEqual(result["totals"]["indicative_heating_cop"], 4.33)

        pump_total = result["totals"]["sources"][f"{APPLIANCE_ID}_1"]
        self.assertEqual(pump_total["heating_consumed_kwh"], 40.0)
        self.assertEqual(pump_total["heating_delivered_kwh"], 130.0)
        self.assertEqual(pump_total["indicative_heating_cop"], 4.33)

        boiler_total = result["totals"]["sources"][f"{APPLIANCE_ID}_1_GasBoiler"]
        self.assertEqual(boiler_total["heating_consumed_kwh"], 5.0)
        self.assertEqual(boiler_total["gas_heating_volume_m3"], 0.5)
        self.assertEqual(boiler_total["gas_total_volume_m3"], 0.6)
        self.assertNotIn("indicative_heating_cop", boiler_total)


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

    async def test_hybrid_devices_gas_volume_and_existing_appliance_sensors(self) -> None:
        """Create linked heat-pump and gas-boiler devices with distinct kWh and m³ entities."""
        entry = await self._setup_entry()
        devices = device_registry.async_entries_for_config_entry(
            device_registry.async_get(self.hass), entry.entry_id
        )
        by_id = {ident: dev for dev in devices for ident in dev.identifiers}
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

        # Existing appliance energy sensor identity and unit remain preserved.
        appliance_ch = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_consumptionData.heatingEnergyConsumed"
        )
        self.assertIsNotNone(appliance_ch)
        ent_reg.async_update_entity(appliance_ch, disabled_by=None)
        await self.hass.config_entries.async_reload(entry.entry_id)
        await self.hass.async_block_till_done()
        app_state = self.hass.states.get(appliance_ch)
        self.assertEqual(app_state.state, "12.0")
        self.assertEqual(
            app_state.attributes["unit_of_measurement"], UnitOfEnergy.KILO_WATT_HOUR
        )

        # Reload created no duplicate devices.
        reloaded_devices = device_registry.async_entries_for_config_entry(
            device_registry.async_get(self.hass), entry.entry_id
        )
        self.assertEqual(len(reloaded_devices), len(devices))

        # Persisted IDs were written to storage.
        saved = await Store(
            self.hass, 1, f"{DOMAIN}_producer_ids_{entry.entry_id}"
        ).async_load()
        self.assertEqual(
            saved[APPLIANCE_ID]["1:GasBoiler:NaturalGas"],
            f"{APPLIANCE_ID}_1_GasBoiler",
        )

    async def test_missing_source_and_invalid_factor_preserve_readings(self) -> None:
        """A dropped source keeps its last reading; invalid gas factors omit m³ sensors."""
        self.dashboard["appliances"][0]["gasCalorificValue"] = 0
        entry = await self._setup_entry()
        ent_reg = entity_registry.async_get(self.hass)
        boiler_kwh = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_energyConsumptionCH"
        )
        boiler_m3 = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_gasVolumeCH"
        )
        self.assertIsNotNone(boiler_kwh)
        self.assertIsNone(boiler_m3)

        # Later report brings a valid gas factor and temporarily omits the gas boiler.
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

        # When the boiler returns with a valid factor, m³ sensors appear dynamically.
        self.api.async_get_daily_consumption.return_value = self.hybrid
        self.clock.return_value += 900
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        boiler_m3 = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_GasBoiler_gasVolumeCH"
        )
        self.assertIsNotNone(boiler_m3)
        self.assertEqual(self.hass.states.get(boiler_m3).state, "0.4")

    async def test_midnight_rollover_resets_sources_once(self) -> None:
        """Daily reset zeros producer counters for one refresh without resetting efficiency."""
        entry = await self._setup_entry()
        coordinator = self.hass.data[DOMAIN][entry.entry_id]["coordinator"]
        ent_reg = entity_registry.async_get(self.hass)
        pump_ch = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_energyConsumptionCH"
        )
        pump_eff = ent_reg.async_get_entity_id(
            "sensor", DOMAIN, f"{DOMAIN}_{APPLIANCE_ID}_1_seasonalEfficiency"
        )

        # Advance past midnight with a late addition to yesterday plus today's reading.
        self.now_patch.now.return_value = datetime(
            2026, 1, 11, 0, 15, tzinfo=ZoneInfo("Europe/Amsterdam")
        )
        yesterday = deepcopy(self.hybrid)
        yesterday["data"][0]["heatingEnergyConsumed"] = 13.0
        yesterday["data"][0]["producerPerformanceStatistics"]["producers"][0][
            "energyConsumptionCH"
        ] = 9.0
        today = deepcopy(self.hybrid)
        today["data"][0]["timeStamp"] = "2026-01-11T00:05:00+00:00"
        today["data"][0]["heatingEnergyConsumed"] = 2.0
        today["data"][0]["producerPerformanceStatistics"]["producers"][0][
            "energyConsumptionCH"
        ] = 1.5
        today["data"][0]["producerPerformanceStatistics"]["producers"][1][
            "energyConsumptionCH"
        ] = 0.5

        async def _by_day(appliance_id, day):
            return today if day == date(2026, 1, 11) else yesterday

        self.api.async_get_daily_consumption.side_effect = _by_day

        # First observation of yesterday's changed total waits 15 minutes to confirm stability.
        self.clock.return_value += 900
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(pump_ch).state, "9.0")

        # Second identical observation 15 minutes later emits the one-refresh zero reset.
        self.clock.return_value += 900
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(pump_ch).state, "0.0")
        self.assertEqual(self.hass.states.get(pump_eff).state, "3.4")

        # Next poll publishes today's buffered reading without an extra request.
        calls_before = self.api.async_get_daily_consumption.await_count
        self.clock.return_value += 60
        await coordinator.async_refresh()
        self.assertEqual(self.hass.states.get(pump_ch).state, "1.5")
        self.assertEqual(self.api.async_get_daily_consumption.await_count, calls_before)

    async def test_energy_history_action_bounds_and_readonly(self) -> None:
        """Accept appliance or source devices, clamp future dates, and leave state intact."""
        entry = await self._setup_entry()
        dev_reg = device_registry.async_get(self.hass)
        appliance_dev = dev_reg.async_get_device({(DOMAIN, APPLIANCE_ID)})
        pump_dev = dev_reg.async_get_device({(DOMAIN, f"{APPLIANCE_ID}_1")})
        zone_dev = dev_reg.async_get_device({(DOMAIN, "test-climate-zone")})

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

        # Climate zone and unknown device IDs are rejected.
        for bad_id in (zone_dev.id, "does-not-exist"):
            with self.assertRaises(ServiceValidationError):
                await self.hass.services.async_call(
                    DOMAIN,
                    SERVICE_GET_ENERGY_HISTORY,
                    {"device_id": bad_id, "start_date": "2026-01-08"},
                    blocking=True,
                    return_response=True,
                )

        # Range starting after latest completed day is rejected.
        with self.assertRaises(ServiceValidationError):
            await self.hass.services.async_call(
                DOMAIN,
                SERVICE_GET_ENERGY_HISTORY,
                {"device_id": appliance_dev.id, "start_date": "2026-01-10"},
                blocking=True,
                return_response=True,
            )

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
        await self.hass.services.async_call(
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

        # API failures raise a translated error without leaking cloud details.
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

        # HTTP 401 starts reauthentication without leaking cloud details.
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
        self.assertNotIn(CLOUD_ERROR_MARKER, "\n".join(logs.output))

    async def test_unknown_source_without_history_reports_unknown(self) -> None:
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
        self.assertNotEqual(self.hass.states.get(appliance_ch).state, STATE_UNKNOWN)
        self.assertEqual(self.hass.states.get(appliance_ch).state, "3.0")
