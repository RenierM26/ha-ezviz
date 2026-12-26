"""Test adapters for published SDK audio command contracts."""

from collections.abc import Mapping
import json
from typing import Any
from unittest.mock import MagicMock


def record_audio_commands(api: Any, command: MagicMock | None = None) -> None:
    """Record logical writes at either SDK transport boundary.

    Tests using the real SDK and a mocked HTTP transport assert the exact wire
    format separately. Decode the SDK's query value here so coordinator tests
    can apply the same state, ordering and failure assertions to either version.
    """
    if command is not None:
        api.set_dev_config_kv = command

    def record_query(serial: str, channel: int, key: str, value: str) -> object:
        return api.set_dev_config_kv(serial, channel, key, json.loads(value))

    api.set_device_key_value = MagicMock(side_effect=record_query)


def audio_wire_fields(kwargs: Mapping[str, Any]) -> Mapping[str, str]:
    """SDK 3 sends audio writes as query parameters, never as form data."""
    assert kwargs.get("data") is None
    return kwargs["params"]
