"""Temporary copy of ``pyezvizapi.selfhosted`` for SDK releases that predate it.

Remove once the manifest requires an SDK version that ships the module.
"""

from .server import (
    DEFAULT_DAS_PORT,
    DEFAULT_LBS_PORT,
    SWITCH_RELAY,
    SWITCH_STATUS_LED,
    DeviceCommandError,
    DeviceNotConnected,
    DeviceState,
    SelfHostedServer,
)

__all__ = [
    "DEFAULT_DAS_PORT",
    "DEFAULT_LBS_PORT",
    "SWITCH_RELAY",
    "SWITCH_STATUS_LED",
    "DeviceCommandError",
    "DeviceNotConnected",
    "DeviceState",
    "SelfHostedServer",
]
