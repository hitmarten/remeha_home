# Working on Remeha Home

This repository contains a Home Assistant custom integration for Remeha Home thermostats. Use Python 3.12 and follow the [developer setup](README.md#development).

## Code and fixtures

- `custom_components/remeha_home_hitmarten/api.py` handles cloud requests. `config_flow.py` handles sign-in and reauthentication in Home Assistant.
- `coordinator.py` polls the API and prepares data for the climate, water heater, number, sensor, binary sensor, and switch entities in the same directory. `schedule.py` converts clock programs into weekly schedules.
- User-facing strings live in `custom_components/remeha_home_hitmarten/translations/`. Keep the English, French, and Dutch translation keys in sync when changing a config-flow string.
- `documentation/api.md` describes the cloud API. Use mocked API calls and synthetic data in `tests/fixtures/` for automated verification. Keep account credentials, tokens, device identifiers, and logs from live systems out of new fixtures and commits.

## Verification

Run these commands from the repository root with the development environment active.

```sh
scripts/lint
python3 -m unittest discover -s tests -v
```
