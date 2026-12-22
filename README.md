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
        Zones that can cool show this mode as Heat/Cool. See [Zones that can cool](#zones-that-can-cool).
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
    - Preheat switch (configuration), if the appliance reports `capabilityPreHeat` and the zone reports `preHeat.enabled`
    - Heating curve slope and base setpoint numbers (configuration), if the zone supports them and Remeha reports both values and all limits
    - Heating activity temperature numbers (configuration), if Remeha reports valid heating activity temperatures. Each number uses the activity's own limits and step (`setPointMin`, `setPointMax`, `increment`); a limit the activity leaves out comes from the zone, and the step defaults to 0.5 °C
- Each hot water zone exposes:
    - The water temperature, if the appliance measures it
    - A [water heater](https://www.home-assistant.io/integrations/water_heater/) with Schedule, Comfort and Eco modes, if the zone reports its controls. The target temperature belongs to the active setpoint, Comfort or Eco, and changing it keeps the current mode. A combi has no Eco setpoint and always uses its Comfort temperature.
    - A Boost switch, if the appliance supports it. Remeha sets the duration, and the `remaining_minutes` attribute shows the time left when reported. Boost can only start in Schedule mode. Turning it off resumes the schedule. The water heater keeps showing Schedule during a boost.
    - The active clock program with its [weekly schedule](#weekly-schedules), if reported
- Each appliance (CV-ketel) exposes the following sensors:
    - The water pressure
    - A water pressure problem sensor, if the appliance reports a pressure when the integration loads. It becomes unknown if the pressure is no longer reported.
    - Whether the appliance is online, and the error status as reported by Remeha (for example `Running`)
    - Holiday Mode binary sensor with `start_date` and `end_date` attributes, if reported
    - Daily energy consumed and delivered, including electricity and natural gas where reported (disabled by default)
    - Electric Seasonal Efficiency, the unitless ratio reported by Remeha (disabled by default). This is separate from a coefficient of performance (COP) calculated from one day's energy totals.
- Each heat source (producer) reported with an `instanceWithinDevice` is exposed as its own device linked to the appliance:
    - Electric heat sources (such as heat pumps) report heating, hot water, cooling and total energy consumed and delivered in kWh, plus their unitless seasonal efficiency.
    - Gas boilers report heating, hot water and total gas consumed in kWh. When Remeha reports a valid positive `gasCalorificValue` (kWh/m³), separate gas-volume sensors in m³ (`device_class: gas`) are also added for the Home Assistant Energy dashboard. The first valid factor seen for a day is kept until the next rollover so kWh and m³ stay proportional.

### Turning on a thermostat in automations
When a zone is off, `climate.turn_on` switches it to Auto and resumes its active clock program. If the zone is already on, the action leaves manual settings, schedules and temporary temperature overrides unchanged. It also leaves zones with an unknown mode unchanged.

To select manual mode, use `climate.set_hvac_mode` with `hvac_mode: heat`. To cancel a temporary override and resume the schedule, use `hvac_mode: auto`.

### Zones that can cool
Remeha has one manual mode for both heating and cooling. The appliance decides which of the two to use. A zone shows that mode as Heat/Cool (`heat_cool`) if Remeha reports that the zone can cool or has cooling activities. Other zones show Heat, even if another zone on the same appliance can cool. The climate entity's `hvac_action` attribute shows `cooling` while the zone is being cooled, including in Auto.

Automations that send `hvac_mode: heat` to a zone that can cool still work. They select manual mode, as before, and the entity then shows `heat_cool`. This **does not prevent cooling**. Update triggers, conditions and templates that check whether such a zone's state is `heat` to check for `heat_cool` instead.

The integration checks cooling activities every 15 minutes and shares the result with the weekly heating schedule. If Remeha leaves out this information, the zone keeps its last known modes. After a restart, a zone shows Heat until Remeha confirms that it can cool.

### Holding a temperature for a fixed time
Use `remeha_home_hitmarten.set_temporary_override` to hold a temperature for 1 minute to 7 days. The zone must be in Auto and support an override end time. The appliance stores the end time and resumes the schedule itself, even if Home Assistant is restarting or offline.

```yaml
action: remeha_home_hitmarten.set_temporary_override
target:
  entity_id: climate.study
data:
  temperature: 19.5
  duration: "03:00:00"
```

Enter the temperature in °C, within the zone's limits. The override continues through schedule changes until its end time. Running the action again replaces the current override. Changing the zone in the Remeha Home app can change the end time.

The climate entity's `override_end_time` attribute shows the end time reported by Remeha, in UTC. It can take about a minute to update after you run the action, and is empty when no override is active. Changing the target temperature in Auto with `climate.set_temperature` or the thermostat card still lasts until the next schedule change.

### Holiday mode
The appliance's **Holiday Mode** binary sensor is on while a holiday is active and exposes `start_date` and `end_date` attributes (empty when unset). Use `remeha_home_hitmarten.set_holiday_mode` (with `start_date` and `end_date`) and `remeha_home_hitmarten.cancel_holiday_mode` targeting that sensor:

- Remeha keeps whole days only, and `end_date` is your **return day**: the holiday ends at midnight UTC at the start of that date. `end_date` must be after both `start_date` and the current UTC date. A `start_date` in the past is accepted.
- Scheduled dates update immediately while the sensor's active state follows the appliance's next poll.
- When a holiday starts while Home Assistant is running, the integration saves pre-holiday zone modes persistently across restarts (`TemporaryOverride` and `Boost` save as plain `Scheduling` / `schedule`; zones already in `FrostProtection` / `Off` are skipped).
- When the holiday ends (naturally or by cancellation in Home Assistant or the Remeha Home app), affected zones still in `FrostProtection` or `Off` are restored. Scheduled climate zones are sent their clock program once more in case the frost-protection setpoint lingers.
- Another mode or clock program selected in the Remeha Home app is preserved.
- A mode, override, preset, or thermostat temperature command from Home Assistant excludes only that zone from recovery, also across restarts. A command that fails, or `water_heater.set_temperature` without `operation_mode`, does not exclude the zone.
- The integration checks the result after 15 seconds and sends each mode at most **3 times** before logging a warning and stopping. While the cloud is unavailable or you need to sign in again, it keeps the saved modes and continues afterwards.

### Daily energy readings
The integration checks energy every 15 minutes using Home Assistant's local date. A counter stays unknown until its first reading. If data is incomplete or Remeha corrects a total downward, the sensor keeps the highest confirmed value for that day. This prevents a false meter reset, but the displayed total can exceed the corrected value.

After midnight, the integration checks both days and saves today's readings while Remeha finishes reporting yesterday's energy. It switches to today once it has a reading for today and complete reports for yesterday agree for at least 15 minutes, including when a corrected value repeats. It switches by 06:00 local time even if reports are missing. Each known daily counter shows zero for one refresh before showing today's reading. This lets Home Assistant recognize the new day even when the totals are similar.

After a restart, the integration requests only today to avoid counting yesterday twice. Late additions to yesterday's totals can be missed if Home Assistant restarts during this period.

Each heat source gets a persistent device ID stored with the config entry. If a hybrid heat pump and gas boiler share the same `instanceWithinDevice`, the heat pump keeps `<appliance>_<instance>` and the gas boiler gets `<appliance>_<instance>_GasBoiler`, regardless of API response order or temporarily missing sources. On `HeatPump` appliances, `<appliance>_<instance>` is reserved for the heat pump even if only the gas boiler appears on the first poll. Existing appliance sensors and units stay unchanged. Indistinguishable duplicate entries are skipped rather than merged.

### Read-only energy history
Use `remeha_home_hitmarten.get_energy_history` to inspect completed daily energy **estimates** for up to 366 inclusive local calendar days without modifying entities or recorder statistics. Select either an appliance device or one of its heat-source devices:

```yaml
action: remeha_home_hitmarten.get_energy_history
data:
  device_id: "<your Remeha appliance or heat-source device>"
  start_date: "2026-01-01"
  end_date: "2026-01-31"
```

- A day counts as complete starting at `06:00` local time the next morning. If `end_date` is omitted or later than the latest completed day, it is shortened to that day. Requests starting after that day, with `start_date` after `end_date`, or spanning more than 366 days are rejected. Daily buckets follow the dates returned by Remeha's daily endpoint (`startDate`..`endDate`).
- The response lists reported `days`, any `missing_days`, any `skipped_duplicate_days`, a `complete` flag, per-source consumption/delivered heat (plus gas volume in m³ converted using the appliance's current `gasCalorificValue` when valid), and appliance totals.
- `indicative_heating_cop` and `indicative_total_cop` are energy-weighted ratios computed from paired Electric delivered/consumed totals (`delivered / consumed`), excluding gas consumption and unpaired days.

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

### Upgrading from v0.1.9

Keep your existing integration entry when updating. On startup, the integration links each climate and hot-water zone to its appliance and repairs missing links. Existing device and entity IDs, including entity IDs you renamed, stay the same.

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

### Verifying a HACS release

The test suite builds the release ZIP and extracts it into a temporary Home Assistant directory. To build the same archive locally, run `python3 scripts/build_release.py <tag> /tmp/remeha-release` with the candidate tag. The ZIP contains the integration files at its root. Only the packaged manifest receives the tag.

Before upload, the build reopens the ZIP and checks its integrity, HACS filename, integration entry point, domain and release tag.

Before a stable release, use a test instance with v0.1.9 installed through HACS.

1. Record the device and entity IDs, then upgrade to the candidate through HACS and restart Home Assistant.
2. Check that `custom_components/remeha_home_hitmarten/manifest.json` contains the candidate tag and the integration loads.
3. Confirm that both zone types link to the correct appliance and that the original IDs remain without duplicates after a reload.
