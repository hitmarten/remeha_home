"""Build a mocked Remeha client from the synthetic responses."""

import json
from pathlib import Path
from unittest.mock import create_autospec

from custom_components.remeha_home_hitmarten.api import RemehaHomeAPI

FIXTURES = Path(__file__).with_name("fixtures")


def mock_remeha_api():
    """Return a fresh mocked client with the responses for one appliance."""
    api = create_autospec(RemehaHomeAPI, instance=True, spec_set=True)
    api.async_get_dashboard.return_value = json.loads(
        (FIXTURES / "dashboard.json").read_text(encoding="utf-8")
    )
    api.async_get_appliance_technical_information.return_value = json.loads(
        (FIXTURES / "technical_information.json").read_text(encoding="utf-8")
    )
    api.async_get_consumption_data_for_today.return_value = json.loads(
        (FIXTURES / "consumption.json").read_text(encoding="utf-8")
    )
    return api
