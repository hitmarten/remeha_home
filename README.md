# Remeha Home integration for Home Assistant
This integration lets you control your Remeha Home thermostats from Home Assistant.

**Before using this integration, make sure you have set up your thermostat in the [Remeha Home](https://play.google.com/store/apps/details?id=com.bdrthermea.application.remeha) app.**
If you are unable to use the Remeha Home app for your thermostat, this integration will not work.

There have been reports by users that this intergration will also work for Baxi, De Dietrich, and Brötje systems (and possibly other BDR Thermea products).
You can simply log in using the credentials that you would use in the respective apps.

## Current features
- All climate zones are exposed as [climate](https://www.home-assistant.io/integrations/climate/) entities with:
    - The following modes:
        - Auto mode: the thermostat will follow the clock program.
        If the target temperature is changed, it will temporarily override the clock program until the next target temperature change in the schedule.
        - Heat mode: the thermostat will be set to manual mode and continuously hold the set temperature.
        - Off mode keeps frost protection active.
    - Three presets for the three clock programs available in the Remeha Home app.
    When a preset is selected, the integration will automatically switch the climate zone to auto mode to make sure the preset is applied.
- Each climate zone also exposes the following sensors/switches:
    - The next schedule setpoint
    - The time at which the next schedule setpoint gets activated
    - The current schedule setpoint
    - The active clock program with its [weekly schedule](#weekly-schedules)
    - The mode reported by Remeha, which distinguishes a temporary override (`TemporaryOverride`) from the schedule (`Scheduling`). The climate entity shows both as Auto.
    - Switch to control fireplace mode
- Each hot water zone exposes the following sensors:
    - The water temperature
    - The active clock program with its [weekly schedule](#weekly-schedules), if reported
- Each appliance (CV-ketel) exposes the following sensors:
    - The water pressure
    - A water pressure problem sensor, if the appliance reports a pressure when the integration loads. It becomes unknown if the pressure is no longer reported.
    - Whether the appliance is online, and the error status as reported by Remeha (for example `Running`)
    - Daily energy consumed and delivered, including electricity and natural gas where reported (disabled by default)
    - Electric Seasonal Efficiency, the unitless ratio reported by Remeha (disabled by default). This is separate from a coefficient of performance (COP) calculated from one day's energy totals.

### Turning on a thermostat in automations
When a zone is off, `climate.turn_on` switches it to Auto and resumes its active clock program. If the zone is already on, the action leaves manual settings, schedules and temporary temperature overrides unchanged. It also leaves zones with an unknown mode unchanged.

To start manual heating, use `climate.set_hvac_mode` with `hvac_mode: heat`. To cancel a temporary override and resume the schedule, use `hvac_mode: auto`.

### Daily energy readings
The integration checks energy every 15 minutes using Home Assistant's local date. A counter stays unknown until its first reading. If data is incomplete or Remeha corrects a total downward, the sensor keeps the highest confirmed value for that day. This prevents a false meter reset, but the displayed total can exceed the corrected value.

After midnight, the integration checks both days and saves today's readings while Remeha finishes reporting yesterday's energy. It switches to today once it has a reading for today and complete reports for yesterday agree for at least 15 minutes, including when a corrected value repeats. It switches by 06:00 local time even if reports are missing. Each known daily counter shows zero for one refresh before showing today's reading. This lets Home Assistant recognize the new day even when the totals are similar.

After a restart, the integration requests only today to avoid counting yesterday twice. Late additions to yesterday's totals can be missed if Home Assistant restarts during this period.

### Weekly schedules
The Clock Program sensors show the number of the active program. Their `schedule` attribute contains the week, starting on Monday:

```yaml
monday:
  - {time: "00:00", mode: Sleep, setpoint: 17.0}
  - {time: "06:30", mode: Home, setpoint: 20.0}
  - {time: "22:30", mode: Sleep, setpoint: 17.0}
tuesday: ...
```

- Times are local to the appliance. If a day has no switch at midnight, its `00:00` entry shows the mode carried over from the day before.
- Heating uses the activity names and temperatures from the Remeha Home app. Hot water uses Comfort and Eco. A combi has no Eco setpoint. Values Remeha does not report are empty.
- Schedules are read-only. Changes to programs and setpoints appear within about 15 minutes, and selecting another program updates the schedule on the next poll. If a read fails, the sensor keeps the last schedule for that program and tries again after 15 minutes. `schedule` is empty until the active program has been read.
- Home Assistant does not store the `schedule` attribute in its history.

### Upgrading Electric Seasonal Efficiency
The sensor keeps its entity ID. Earlier versions labeled the ratio as kWh. If you enabled this sensor, check [Statistics](https://my.home-assistant.io/redirect/developer_statistics) after upgrading. If Home Assistant flags a unit change, it may pause new statistics for this sensor. Select **Fix issue** and update the old unit to match the unitless sensor **without converting the values**. The recorded numbers are already ratios. Keep the existing statistics to preserve your history. [Home Assistant's statistics guide](https://www.home-assistant.io/docs/tools/dev-tools/#fixing-a-statistics-issue) explains the options.

## Installation

### Install with HACS (recommended)
[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=hitmarten&repository=remeha_home&category=integration)

Do you have [HACS](https://hacs.xyz/) installed?
Click the button or follow the instructions.
1. Search integrations for **Remeha Home**
1. Click `Install`
1. Restart Home Assistant
1. See [Setup](#setup)

### Install manually

1. Install this platform by creating a `custom_components` folder in the same folder as your configuration.yaml, if it doesn't already exist.
2. Copy the `custom_components/remeha_home_hitmarten` folder from this repository into your Home Assistant `custom_components` folder.

If you previously installed this fork manually in `custom_components/remeha_home`, rename that folder to `remeha_home_hitmarten` before updating. Restart Home Assistant after copying the files.

## Setup
1. In Home Assitant click on `Configuration`
1. Click on `Devices & Services`
1. Click on `+ Add integration`
1. Search for and select `Remeha Home`
1. Enter your email address and password
1. Click "Next"
1. Enjoy

New entries are titled **Remeha Home**. During upgrade, Home Assistant renames older entries whose title is a standalone email address to **Remeha Home**.

## API documentation
For information on the Remeha Home API see [API documentation](documentation/api.md).

## Development

From the repository root, create a Python 3.12 virtual environment and install the development dependencies. If you use Ubuntu 24.04's system Python, install `python3.12-venv` first.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
scripts/setup
```

Run the same lint and test commands used in CI.

```sh
scripts/lint
python3 -m unittest discover -s tests -v
```

The tests use mocked API responses and run without a Remeha account or thermostat. To apply Ruff's automatic fixes, run `scripts/lint --fix`.
CI runs the suite against the pinned Home Assistant version and the official stable Home Assistant container.

For manual Home Assistant testing, run `scripts/develop` and open `http://localhost:8123`. This instance uses the repository's `config/` directory.

See [AGENTS.md](AGENTS.md) for a map of the integration and guidance on test fixtures.
