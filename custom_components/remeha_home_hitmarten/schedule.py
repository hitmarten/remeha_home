"""Turn Remeha clock programs into weekly schedules in local wall-clock time."""

from dataclasses import dataclass
from datetime import time

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MIDNIGHT = "00:00"

# The name and setpoint for each activity that a switching point can select.
Activities = dict[int | bool, tuple[str | None, float | None]]


@dataclass(frozen=True)
class SwitchPoint:
    """The activity that starts at a local time on a weekday, with Monday as 0."""

    day: int
    time: str
    activity: int | bool | None
    setpoint: float | None


def parse_switch_points(response: dict) -> list[SwitchPoint]:
    """Read a program in week order, rejecting points that cannot be placed in the week."""
    points = []
    for point in response["switchPoints"] or []:
        if point["day"] not in range(7):
            raise ValueError("Unexpected day")
        points.append(
            SwitchPoint(
                day=(point["day"] - 1) % 7,  # The API starts the week on Sunday.
                time=time.fromisoformat(point["time"]).strftime("%H:%M"),
                activity=point.get("activity", point.get("comfortActive")),
                setpoint=point.get("customValue"),
            )
        )
    return sorted(points, key=lambda point: (point.day, point.time))


def heating_activities(response: list[dict]) -> Activities:
    """Skip the cooling activities, which reuse the same numbers."""
    return {
        activity["activityNumber"]: (activity.get("name"), activity.get("temperature"))
        for activity in response
        if activity["type"] == "Heating"
    }


def hot_water_activities(zone: dict) -> Activities:
    """Use the zone's current setpoints. A combi does not heat water in Eco."""
    eco = None if zone.get("dhwType") == "Combi" else zone.get("reducedSetpoint")
    return {True: ("Comfort", zone.get("comfortSetPoint")), False: ("Eco", eco)}


def week_schedule(points: list[SwitchPoint], activities: Activities) -> dict[str, list[dict]]:
    """List each day's activities, starting with the one still active at midnight."""
    week = {day: [] for day in DAYS}
    entry = None
    for point in points:
        mode, setpoint = activities.get(point.activity, (None, None))
        if point.setpoint is not None:
            setpoint = point.setpoint
        entry = {"time": point.time, "mode": mode, "setpoint": setpoint}
        week[DAYS[point.day]].append(entry)

    # Sunday's last activity continues into Monday.
    for entries in week.values():
        if entry and (not entries or entries[0]["time"] != MIDNIGHT):
            entries.insert(0, {**entry, "time": MIDNIGHT})
        entry = entries[-1] if entries else None
    return week
