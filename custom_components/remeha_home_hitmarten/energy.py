"""Daily energy readings from Remeha Home."""

from dataclasses import dataclass, field
from datetime import date, datetime
from math import isfinite

from .const import APPLIANCE_SENSOR_TYPES

EFFICIENCY = "seasonalEfficiencyElectric"
ENERGY_KEYS = {
    sensor.key.removeprefix("consumptionData.")
    for sensor in APPLIANCE_SENSOR_TYPES
    if sensor.key.startswith("consumptionData.")
}
AGGREGATES = {
    f"{use}Energy{direction}"
    for use in ("heating", "hotWater", "cooling")
    for direction in ("Consumed", "Delivered")
}
PRODUCER_STATS = [
    f"energy{direction}{use}"
    for direction in ("Consumption", "Production")
    for use in ("CH", "DHW", "Cooling", "Total")
]


def _valid(value) -> bool:
    """Accept only non-negative finite readings, excluding JSON booleans."""
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and isfinite(value)
        and value >= 0
    )


@dataclass(frozen=True)
class EnergyReading:
    """Keep counters separate from the reported seasonal ratio."""

    counters: dict[str, float] = field(default_factory=dict)
    contributors: dict[str, int] = field(default_factory=dict)
    efficiency: float | None = None

    def merge(self, fresh: "EnergyReading") -> "EnergyReading":
        """Only advance a daily total when all known contributors reported."""
        counters = self.counters.copy()
        contributors = self.contributors.copy()
        for key, value in fresh.counters.items():
            if value < counters.get(key, 0):
                continue
            if key in fresh.contributors:
                count = fresh.contributors[key]
                if count < contributors.get(key, 0):
                    continue
                contributors[key] = count
            counters[key] = value
        efficiency = self.efficiency if fresh.efficiency is None else fresh.efficiency
        return EnergyReading(counters, contributors, efficiency)

    def sensor_values(self, *, reset: bool = False) -> dict:
        """Only reset previously known daily counters, never the seasonal ratio."""
        values = dict.fromkeys(ENERGY_KEYS)
        values.update(dict.fromkeys(self.counters, 0.0) if reset else self.counters)
        values[EFFICIENCY] = self.efficiency
        return values


def parse_energy(records: list, day: date) -> EnergyReading:
    """Read the requested daily bucket, accepting older records without a flag."""
    for record in records:
        timestamp = record.get("timeStamp")
        if timestamp is not None and datetime.fromisoformat(timestamp).date() != day:
            continue
        if record.get("isDataReported", True) is not True:
            continue
        counters = {key: record[key] for key in AGGREGATES if _valid(record.get(key))}
        stats = record.get("producerPerformanceStatistics")
        if stats is None:
            return EnergyReading(counters)
        producers = stats["producers"]
        if not isinstance(producers, list):
            raise TypeError("Expected producers")
        return _add_producers(counters, producers)
    return EnergyReading()


def _add_producers(counters: dict, producers: list) -> EnergyReading:
    """Skip partial sums even if a single producer already exceeds the old total."""
    groups = {}
    efficiency = None
    for producer in producers:
        energy_type = producer["energyType"]
        if producer.get("isDataReported", True) is not True:
            producer = {}
        groups.setdefault(energy_type, []).append(producer)
        if energy_type == "Electric" and _valid(producer.get("seasonalEfficiency")):
            efficiency = producer["seasonalEfficiency"]

    contributors = {}
    for energy_type, group in groups.items():
        for stat in PRODUCER_STATS:
            values = [producer.get(stat) for producer in group]
            key = f"{stat}{energy_type}"
            if key in ENERGY_KEYS and all(_valid(value) for value in values):
                counters[key] = sum(values)
                contributors[key] = len(group)
    return EnergyReading(counters, contributors, efficiency)
