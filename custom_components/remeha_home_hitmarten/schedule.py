"""Turn Remeha clock programs into weekly schedules in local wall-clock time."""

from datetime import time

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MIDNIGHT = "00:00"

# The name and setpoint for each activity that a switching point can select.
Activities = dict[int | bool, tuple[str | None, float | None]]


def heating_activities(response: list[dict]) -> Activities:
    """Skip the cooling activities, which reuse the same numbers."""
    return {
        activity["activityNumber"]: (activity.get("name"), activity.get("temperature"))
        for activity in response
        if activity.get("type") == "Heating"
    }


def hot_water_activities(zone: dict) -> Activities:
    """Use the zone's own setpoints. A combi does not heat water in Eco."""
    eco = None if zone.get("dhwType") == "Combi" else zone.get("reducedSetpoint")
    return {True: ("Comfort", zone.get("comfortSetPoint")), False: ("Eco", eco)}


def week_schedule(
    program: dict, activities: Activities, expected_number: int
) -> dict[str, list[dict]]:
    """List each day's activities, starting with the one still active at midnight."""
    number = program.get("timeProgramNumber")
    if isinstance(number, bool) or number != expected_number:
        raise ValueError("Unexpected time program number")
    week = {day: [] for day in DAYS}
    for point in program["switchPoints"] or []:
        # Skipping a point without a valid day or time would show the wrong activity.
        if point["day"] not in range(7):
            raise ValueError("Unexpected day")
        activity = point.get("activity", point.get("comfortActive"))
        mode, setpoint = activities.get(activity, (None, None))
        custom = point.get("customValue")
        # The API counts days from Sunday, which is the last day of this week.
        week[DAYS[point["day"] - 1]].append(
            {
                "time": time.fromisoformat(point["time"]).strftime("%H:%M"),
                "mode": mode,
                "setpoint": setpoint if custom is None else custom,
            }
        )
    for entries in week.values():
        entries.sort(key=lambda entry: entry["time"])

    # The last activity of the week continues into Monday.
    previous = next((entries[-1] for entries in reversed(week.values()) if entries), None)
    if previous is not None:
        for entries in week.values():
            if not entries or entries[0]["time"] != MIDNIGHT:
                entries.insert(0, {**previous, "time": MIDNIGHT})
            previous = entries[-1]
    return week
