"""Daily energy readings, producer identity resolution, and history summaries."""

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import logging
from math import isfinite
import re

from .const import (
    APPLIANCE_SENSOR_TYPES,
    NATURAL_GAS_VOLUME_SENSOR_TYPES,
    PRODUCER_SENSOR_TYPES,
)

_LOGGER = logging.getLogger(__name__)

EFFICIENCY = "seasonalEfficiencyElectric"
SOURCE_EFFICIENCY = "seasonalEfficiency"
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
GAS_VOLUME_MAP = {
    "energyConsumptionCH": "gasVolumeCH",
    "energyConsumptionDHW": "gasVolumeDHW",
    "energyConsumptionTotal": "gasVolumeTotal",
}
_SAFE_SUFFIX = re.compile(r"[^A-Za-z0-9_-]")


def _valid(value) -> bool:
    """Accept only non-negative finite readings, excluding JSON booleans."""
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and isfinite(value)
        and value >= 0
    )


def valid_calorific_value(value) -> float | None:
    """Return a strictly positive finite gas conversion factor (kWh/m³), or None."""
    if (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and isfinite(value)
        and value > 0
    ):
        return float(value)
    return None


def gas_volume_m3(kwh, calorific_value) -> float | None:
    """Convert gas energy in kWh to volume in m³ when the factor is valid."""
    factor = valid_calorific_value(calorific_value)
    if factor is None or not _valid(kwh):
        return None
    try:
        volume = kwh / factor
    except OverflowError:
        return None
    if not isfinite(volume):
        return None
    return round(volume, 3)


def _ratio(delivered, consumed) -> float | None:
    """Calculate indicative COP from paired energy totals without dividing by zero."""
    if _valid(delivered) and _valid(consumed) and consumed > 0:
        return round(delivered / consumed, 2)
    return None


def _rounded_sum(values: list[float]) -> float | None:
    """Sum reported values, returning None when nothing was reported."""
    return round(sum(values), 3) if values else None


def _text(value) -> str:
    """Return a stripped string field or empty string."""
    return value.strip() if isinstance(value, str) else ""


def _valid_instance(value) -> int | None:
    """Accept non-negative integer producer instances, excluding booleans."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def producer_display_name(
    producer_type: str, energy_type: str, instance: int, *, include_instance: bool = False
) -> str:
    """Build a readable device name for a heat source."""
    lowered = producer_type.lower()
    if lowered.startswith("heatpump"):
        base = "Heat Pump"
    elif "boiler" in lowered:
        base = "Gas Boiler"
    elif "solar" in lowered:
        base = "Solar Thermal"
    elif energy_type == "Electric":
        base = "Electric Heat Source"
    elif energy_type == "NaturalGas":
        base = "Gas Heat Source"
    else:
        base = "Heat Source"
    return f"{base} {instance}" if include_instance else base


def completed_day_limit(local_now: datetime, rollover_hour: int) -> date:
    """Return the latest calendar day whose Remeha reports are complete."""
    days_back = 1 if local_now.hour >= rollover_hour else 2
    return local_now.date() - timedelta(days=days_back)


def producer_sensor_keys(energy_type: str, *, include_gas_volume: bool = False) -> tuple[str, ...]:
    """Return the sensor description keys exposed for a heat source."""
    keys = [sensor.key for sensor in PRODUCER_SENSOR_TYPES.get(energy_type, ())]
    if energy_type == "NaturalGas" and include_gas_volume:
        keys.extend(sensor.key for sensor in NATURAL_GAS_VOLUME_SENSOR_TYPES)
    return tuple(keys)


def _producer_signature(producer: dict) -> tuple[int, str, str] | None:
    """Return the identifying tuple of a producer, or None when unidentifiable."""
    instance = _valid_instance(producer.get("instanceWithinDevice"))
    if instance is None:
        return None
    return (instance, _text(producer.get("producerType")), _text(producer.get("energyType")))


def _signature_key(signature: tuple[int, str, str]) -> str:
    """Serialize a producer signature for persistent storage."""
    instance, producer_type, energy_type = signature
    return f"{instance}:{producer_type}:{energy_type}"


class ProducerIdResolver:
    """Assign deterministic, persistent device IDs to an appliance's heat sources."""

    def __init__(self, assignments: dict | None = None) -> None:
        """Load validated ID assignments from storage."""
        self.assignments: dict[str, dict[str, str]] = {}
        if not isinstance(assignments, dict):
            return
        for appliance_id, mapping in assignments.items():
            if not isinstance(appliance_id, str) or not isinstance(mapping, dict):
                continue
            cleaned = {
                key: value
                for key, value in mapping.items()
                if isinstance(key, str) and isinstance(value, str) and value
            }
            if cleaned:
                self.assignments[appliance_id] = cleaned

    def snapshot(self) -> dict[str, dict[str, str]]:
        """Return a JSON-serializable copy of all assignments."""
        return {
            appliance_id: dict(mapping)
            for appliance_id, mapping in self.assignments.items()
        }

    def resolve(
        self,
        appliance_id: str,
        producers: list[dict],
        *,
        appliance_type: str | None = None,
        log_duplicates: bool = True,
    ) -> tuple[list[tuple[dict, str]], bool, bool]:
        """Resolve producer entries to stable IDs, skipping indistinguishable duplicates."""
        signatures = [
            _producer_signature(producer) if isinstance(producer, dict) else None
            for producer in producers
        ]
        counts = Counter(sig for sig in signatures if sig is not None)
        skipped_duplicates = any(count > 1 for count in counts.values())
        if skipped_duplicates and log_duplicates:
            _LOGGER.warning("Skipping duplicate indistinguishable heat source entries")

        candidates = [
            (producer, sig)
            for producer, sig in zip(producers, signatures, strict=True)
            if sig is not None and counts[sig] == 1
        ]
        # Deterministic ordering keeps colliding IDs identical regardless of response order.
        candidates.sort(
            key=lambda item: (
                item[1][0],
                0 if item[1][2] == "Electric" else 1,
                item[1][1],
                item[1][2],
            )
        )

        existing = dict(self.assignments.get(appliance_id, {}))
        used_ids = set(existing.values())
        changed = False
        resolved: list[tuple[dict, str]] = []
        is_heat_pump_appliance = appliance_type == "HeatPump"

        for producer, sig in candidates:
            instance, producer_type, energy_type = sig
            sig_key = _signature_key(sig)
            if sig_key in existing:
                resolved.append((producer, existing[sig_key]))
                continue

            base_id = f"{appliance_id}_{instance}"
            reserve_base_for_heat_pump = (
                is_heat_pump_appliance and energy_type != "Electric"
            )
            if base_id not in used_ids and not reserve_base_for_heat_pump:
                source_id = base_id
            else:
                raw_suffix = producer_type or energy_type or "Source"
                suffix = _SAFE_SUFFIX.sub("", raw_suffix) or "Source"
                candidate_id = f"{base_id}_{suffix}"
                counter = 2
                while candidate_id in used_ids:
                    candidate_id = f"{base_id}_{suffix}_{counter}"
                    counter += 1
                source_id = candidate_id

            existing[sig_key] = source_id
            used_ids.add(source_id)
            changed = True
            resolved.append((producer, source_id))

        if changed:
            self.assignments[appliance_id] = existing
        return resolved, changed, skipped_duplicates

    def appliance_id_for_source(self, source_id: str) -> str | None:
        """Return the appliance ID that owns a persisted heat-source ID."""
        for appliance_id, mapping in self.assignments.items():
            if source_id in mapping.values():
                return appliance_id
        return None


@dataclass(frozen=True)
class EnergyReading:
    """Keep appliance counters, per-source counters, and seasonal ratios separate."""

    counters: dict[str, float] = field(default_factory=dict)
    contributors: dict[str, int] = field(default_factory=dict)
    efficiency: float | None = None
    sources: dict[str, "EnergyReading"] = field(default_factory=dict)

    def has_counters(self) -> bool:
        """Return whether the appliance or any heat source has confirmed counters."""
        return bool(self.counters) or any(source.counters for source in self.sources.values())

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

        sources = {}
        for source_id in set(self.sources) | set(fresh.sources):
            if source_id not in fresh.sources:
                sources[source_id] = self.sources[source_id]
            elif source_id not in self.sources:
                sources[source_id] = fresh.sources[source_id]
            else:
                sources[source_id] = self.sources[source_id].merge(fresh.sources[source_id])
        return EnergyReading(counters, contributors, efficiency, sources)

    def sensor_values(self, *, reset: bool = False) -> dict:
        """Only reset previously known daily counters, never the seasonal ratio."""
        values = dict.fromkeys(ENERGY_KEYS)
        values.update(dict.fromkeys(self.counters, 0.0) if reset else self.counters)
        values[EFFICIENCY] = self.efficiency
        return values

    def source_sensor_values(
        self,
        source_id: str,
        keys: tuple[str, ...],
        *,
        reset: bool = False,
        calorific_value: float | None = None,
    ) -> dict:
        """Build sensor values for one source, deriving gas m³ from raw kWh counters."""
        values = dict.fromkeys(keys)
        source = self.sources.get(source_id)
        if source is None:
            return values
        if reset:
            for key in source.counters:
                if key in values:
                    values[key] = 0.0
                volume_key = GAS_VOLUME_MAP.get(key)
                if volume_key in values:
                    values[volume_key] = 0.0
        else:
            for key, value in source.counters.items():
                if key in values:
                    values[key] = value
                volume_key = GAS_VOLUME_MAP.get(key)
                if volume_key in values:
                    values[volume_key] = gas_volume_m3(value, calorific_value)
        if SOURCE_EFFICIENCY in values:
            values[SOURCE_EFFICIENCY] = source.efficiency
        return values


@dataclass(frozen=True)
class EnergySample:
    """Parsed reading for one day together with resolved producer metadata."""

    reading: EnergyReading = field(default_factory=EnergyReading)
    source_metadata: dict[str, dict] = field(default_factory=dict)


def _find_day_record(records: list, day: date) -> dict | None:
    """Return the reported record for the requested date, or None."""
    for record in records:
        if not isinstance(record, dict):
            continue
        timestamp = record.get("timeStamp")
        if timestamp is not None and datetime.fromisoformat(timestamp).date() != day:
            continue
        if record.get("isDataReported", True) is not True:
            continue
        return record
    return None


def parse_energy_sample(
    records: list,
    day: date,
    *,
    appliance_id: str,
    resolver: ProducerIdResolver,
    calorific_value=None,
    appliance_type: str | None = None,
) -> EnergySample:
    """Parse appliance totals and resolved heat-source readings for a single day."""
    record = _find_day_record(records, day)
    if record is None:
        return EnergySample()
    counters = {key: record[key] for key in AGGREGATES if _valid(record.get(key))}
    stats = record.get("producerPerformanceStatistics")
    if stats is None:
        return EnergySample(EnergyReading(counters))
    producers = stats["producers"]
    if not isinstance(producers, list):
        raise TypeError("Expected producers")

    base_reading = _add_producers(counters, producers)
    resolved, _, _ = resolver.resolve(
        appliance_id, producers, appliance_type=appliance_type
    )
    factor = valid_calorific_value(calorific_value)
    sources: dict[str, EnergyReading] = {}
    source_metadata: dict[str, dict] = {}
    name_counts = Counter(
        producer_display_name(
            _text(producer.get("producerType")),
            _text(producer.get("energyType")),
            _valid_instance(producer.get("instanceWithinDevice")) or 0,
        )
        for producer, _ in resolved
    )

    for producer, source_id in resolved:
        producer_type = _text(producer.get("producerType"))
        energy_type = _text(producer.get("energyType"))
        instance = _valid_instance(producer.get("instanceWithinDevice")) or 0
        base_name = producer_display_name(producer_type, energy_type, instance)
        source_metadata[source_id] = {
            "appliance_id": appliance_id,
            "producer_type": producer_type,
            "energy_type": energy_type,
            "name": producer_display_name(
                producer_type,
                energy_type,
                instance,
                include_instance=name_counts[base_name] > 1,
            ),
            "include_instance": name_counts[base_name] > 1,
            "model": producer_type or energy_type or "Heat Source",
            "has_gas_volume": energy_type == "NaturalGas" and factor is not None,
        }

        if producer.get("isDataReported", True) is not True:
            sources[source_id] = EnergyReading()
            continue

        allowed = set(producer_sensor_keys(energy_type, include_gas_volume=False))
        src_counters = {
            stat: producer[stat]
            for stat in PRODUCER_STATS
            if stat in allowed and _valid(producer.get(stat))
        }
        src_efficiency = (
            producer["seasonalEfficiency"]
            if energy_type == "Electric" and _valid(producer.get("seasonalEfficiency"))
            else None
        )
        sources[source_id] = EnergyReading(src_counters, efficiency=src_efficiency)

    return EnergySample(
        EnergyReading(
            base_reading.counters,
            base_reading.contributors,
            base_reading.efficiency,
            sources,
        ),
        source_metadata,
    )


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


def _num(value) -> float | None:
    """Return a valid non-negative float or None."""
    return float(value) if _valid(value) else None


_APPLIANCE_HISTORY_FIELDS = {
    "appliance_heating_consumed_kwh": "heatingEnergyConsumed",
    "appliance_heating_delivered_kwh": "heatingEnergyDelivered",
    "appliance_hot_water_consumed_kwh": "hotWaterEnergyConsumed",
    "appliance_hot_water_delivered_kwh": "hotWaterEnergyDelivered",
    "appliance_cooling_consumed_kwh": "coolingEnergyConsumed",
    "appliance_cooling_delivered_kwh": "coolingEnergyDelivered",
}
_SOURCE_HISTORY_FIELDS = {
    "heating_consumed_kwh": "energyConsumptionCH",
    "heating_delivered_kwh": "energyProductionCH",
    "hot_water_consumed_kwh": "energyConsumptionDHW",
    "hot_water_delivered_kwh": "energyProductionDHW",
    "cooling_consumed_kwh": "energyConsumptionCooling",
    "cooling_delivered_kwh": "energyProductionCooling",
    "total_consumed_kwh": "energyConsumptionTotal",
    "total_delivered_kwh": "energyProductionTotal",
}
_GAS_HISTORY_FIELDS = {
    "gas_heating_volume_m3": "energyConsumptionCH",
    "gas_hot_water_volume_m3": "energyConsumptionDHW",
    "gas_total_volume_m3": "energyConsumptionTotal",
}


def _index_reported_days(records: list, start_date: date, end_date: date) -> dict[date, dict]:
    """Index valid, reported daily records in range (first record wins per date)."""
    by_day: dict[date, dict] = {}
    saw_duplicate_day = False
    for record in records:
        if not isinstance(record, dict) or record.get("isDataReported", True) is not True:
            continue
        timestamp = record.get("timeStamp")
        if not isinstance(timestamp, str):
            continue
        try:
            day = datetime.fromisoformat(timestamp).date()
        except ValueError:
            continue
        if start_date <= day <= end_date:
            if day in by_day:
                saw_duplicate_day = True
                continue
            by_day[day] = record
    if saw_duplicate_day:
        _LOGGER.warning("Ignoring duplicate daily energy history records for the same date")
    return by_day


def _add_cop_pair(
    totals: list[float], consumed: float | None, delivered: float | None
) -> None:
    """Accumulate paired Electric energy readings for weighted COP."""
    if consumed is not None and delivered is not None and consumed > 0:
        totals[0] += delivered
        totals[1] += consumed


def _summarize_source_record(
    producer: dict,
    source_id: str,
    factor: float | None,
    source_acc: dict[str, dict],
) -> tuple[dict, tuple[float | None, float | None], tuple[float | None, float | None]]:
    """Build one source's daily summary and return its Electric COP pairs."""
    producer_type = _text(producer.get("producerType"))
    energy_type = _text(producer.get("energyType"))
    src_entry: dict = {
        "source_id": source_id,
        "producer_type": producer_type or None,
        "energy_type": energy_type or None,
    }
    acc = source_acc.setdefault(
        source_id,
        {
            "producer_type": producer_type or None,
            "energy_type": energy_type or None,
            "fields": {key: [] for key in _SOURCE_HISTORY_FIELDS},
            "gas_fields": {key: [] for key in _GAS_HISTORY_FIELDS},
            "cop_ch": [0.0, 0.0],
            "cop_total": [0.0, 0.0],
        },
    )
    for out_key, raw_key in _SOURCE_HISTORY_FIELDS.items():
        value = _num(producer.get(raw_key))
        src_entry[out_key] = value
        if value is not None:
            acc["fields"][out_key].append(value)

    if energy_type == "NaturalGas" and factor is not None:
        for out_key, raw_key in _GAS_HISTORY_FIELDS.items():
            volume = gas_volume_m3(producer.get(raw_key), factor)
            src_entry[out_key] = volume
            if volume is not None:
                acc["gas_fields"][out_key].append(volume)

    if energy_type != "Electric":
        return src_entry, (None, None), (None, None)

    ch_pair = (src_entry["heating_consumed_kwh"], src_entry["heating_delivered_kwh"])
    tot_pair = (src_entry["total_consumed_kwh"], src_entry["total_delivered_kwh"])
    src_entry["indicative_heating_cop"] = _ratio(ch_pair[1], ch_pair[0])
    src_entry["indicative_total_cop"] = _ratio(tot_pair[1], tot_pair[0])
    _add_cop_pair(acc["cop_ch"], *ch_pair)
    _add_cop_pair(acc["cop_total"], *tot_pair)
    return src_entry, ch_pair, tot_pair


def build_energy_history(
    records: list,
    appliance_id: str,
    start_date: date,
    end_date: date,
    *,
    requested_end_date: date,
    device_id: str,
    calorific_value=None,
    resolver: ProducerIdResolver | None = None,
    appliance_type: str | None = None,
) -> dict:
    """Summarize completed daily records with missing days and indicative COP."""
    if not isinstance(records, list):
        raise TypeError("Expected consumption records")
    id_resolver = (
        ProducerIdResolver(resolver.snapshot())
        if resolver is not None
        else ProducerIdResolver()
    )
    factor = valid_calorific_value(calorific_value)
    by_day = _index_reported_days(records, start_date, end_date)

    appliance_acc: dict[str, list[float]] = {key: [] for key in _APPLIANCE_HISTORY_FIELDS}
    source_acc: dict[str, dict] = {}
    period_cop_ch = [0.0, 0.0]
    period_cop_total = [0.0, 0.0]
    missing_days: list[str] = []
    skipped_duplicate_days: list[str] = []
    days: list[dict] = []

    cursor = start_date
    while cursor <= end_date:
        record = by_day.get(cursor)
        if record is None:
            missing_days.append(cursor.isoformat())
            cursor += timedelta(days=1)
            continue

        day_entry: dict = {"date": cursor.isoformat()}
        for out_key, raw_key in _APPLIANCE_HISTORY_FIELDS.items():
            value = _num(record.get(raw_key))
            day_entry[out_key] = value
            if value is not None:
                appliance_acc[out_key].append(value)

        stats = record.get("producerPerformanceStatistics")
        raw_producers = stats.get("producers") if isinstance(stats, dict) else []
        if not isinstance(raw_producers, list):
            raw_producers = []
        resolved, _, skipped_duplicates = id_resolver.resolve(
            appliance_id,
            raw_producers,
            appliance_type=appliance_type,
            log_duplicates=False,
        )
        if skipped_duplicates:
            skipped_duplicate_days.append(cursor.isoformat())

        day_cop_ch = [0.0, 0.0]
        day_cop_total = [0.0, 0.0]
        day_sources: list[dict] = []
        for producer, source_id in resolved:
            if producer.get("isDataReported", True) is not True:
                continue
            src_entry, ch_pair, tot_pair = _summarize_source_record(
                producer, source_id, factor, source_acc
            )
            _add_cop_pair(day_cop_ch, *ch_pair)
            _add_cop_pair(period_cop_ch, *ch_pair)
            _add_cop_pair(day_cop_total, *tot_pair)
            _add_cop_pair(period_cop_total, *tot_pair)
            day_sources.append(src_entry)

        day_entry["indicative_heating_cop"] = _ratio(day_cop_ch[0], day_cop_ch[1])
        day_entry["indicative_total_cop"] = _ratio(day_cop_total[0], day_cop_total[1])
        day_entry["sources"] = day_sources
        days.append(day_entry)
        cursor += timedelta(days=1)

    if skipped_duplicate_days:
        _LOGGER.warning(
            "Skipped duplicate indistinguishable heat source entries on %s day(s)",
            len(skipped_duplicate_days),
        )

    source_totals: dict[str, dict] = {}
    for source_id, acc in source_acc.items():
        summary = {
            "producer_type": acc["producer_type"],
            "energy_type": acc["energy_type"],
            **{key: _rounded_sum(values) for key, values in acc["fields"].items()},
        }
        if acc["energy_type"] == "NaturalGas" and factor is not None:
            for key, values in acc["gas_fields"].items():
                summary[key] = _rounded_sum(values)
        if acc["energy_type"] == "Electric":
            summary["indicative_heating_cop"] = _ratio(acc["cop_ch"][0], acc["cop_ch"][1])
            summary["indicative_total_cop"] = _ratio(
                acc["cop_total"][0], acc["cop_total"][1]
            )
        source_totals[source_id] = summary

    return {
        "device_id": device_id,
        "requested_start_date": start_date.isoformat(),
        "requested_end_date": requested_end_date.isoformat(),
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "complete": not missing_days,
        "missing_days": missing_days,
        "skipped_duplicate_days": skipped_duplicate_days,
        "estimates": True,
        "totals": {
            **{key: _rounded_sum(values) for key, values in appliance_acc.items()},
            "indicative_heating_cop": _ratio(period_cop_ch[0], period_cop_ch[1]),
            "indicative_total_cop": _ratio(period_cop_total[0], period_cop_total[1]),
            "sources": source_totals,
        },
        "days": days,
    }
