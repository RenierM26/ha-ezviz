"""Validation and form schema for cloud-free local-device entries."""

from ipaddress import IPv4Address
import re
import socket
from typing import Any

import probatio

from homeassistant.const import CONF_NAME, CONF_TYPE
from homeassistant.core import HomeAssistant

from .const import (
    ATTR_SERIAL,
    ATTR_TYPE_LOCAL_DEVICE,
    CONF_LOCAL_SERVER_ADDRESS,
    CONF_VERIFICATION_CODE,
)

# Label sub-serials are 9 characters today (e.g. Q12345678); allow some margin.
_SERIAL = re.compile(r"[A-Z0-9]{6,16}")
_VERIFICATION_CODE = re.compile(r"[A-Z0-9]{6}")


def _source_ip() -> str:
    """Return the LAN address used for outbound traffic (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))  # TEST-NET-1: route lookup only
            return str(sock.getsockname()[0])
        except OSError:
            return ""


async def local_device_schema(hass: HomeAssistant) -> probatio.Schema:
    """Form for serial, verification code and the address devices must reach."""
    address = await hass.async_add_executor_job(_source_ip)
    return probatio.Schema(
        {
            probatio.Required(ATTR_SERIAL): str,
            probatio.Required(CONF_VERIFICATION_CODE): str,
            probatio.Required(CONF_LOCAL_SERVER_ADDRESS, default=address): str,
            probatio.Optional(CONF_NAME): str,
        }
    )


def local_device_entry(
    user_input: dict[str, Any],
) -> tuple[dict[str, str] | None, dict[str, str]]:
    """Return normalized entry data, or form errors."""
    errors: dict[str, str] = {}
    serial = str(user_input.get(ATTR_SERIAL, "")).strip().upper()
    code = str(user_input.get(CONF_VERIFICATION_CODE, "")).strip().upper()
    address = str(user_input.get(CONF_LOCAL_SERVER_ADDRESS, "")).strip()
    if not _SERIAL.fullmatch(serial):
        errors[ATTR_SERIAL] = "invalid_serial"
    if not _VERIFICATION_CODE.fullmatch(code):
        errors[CONF_VERIFICATION_CODE] = "invalid_verification_code"
    try:
        IPv4Address(address)
    except ValueError:
        errors[CONF_LOCAL_SERVER_ADDRESS] = "invalid_server_address"
    if errors:
        return None, errors
    return {
        CONF_TYPE: ATTR_TYPE_LOCAL_DEVICE,
        ATTR_SERIAL: serial,
        CONF_VERIFICATION_CODE: code,
        CONF_LOCAL_SERVER_ADDRESS: address,
    }, {}
