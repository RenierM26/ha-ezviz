"""Receive opt-in Air Husky channel-one motion without polling the cloud."""

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from ipaddress import IPv4Address
import logging
import re
from typing import Any, override

from pyezvizapi.push.lan import LanAlarmEvent, LanAlarmListener

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect

from .const import DOMAIN
from .entity import EzvizEntityIdMixin

_LOGGER = logging.getLogger(__name__)
CONF_LOCAL_MOTION = "local_motion"
DEFAULT_PORT = 7200
MOTION_HOLD_SECONDS = 30
AIR_HUSKY_MODEL = "cv310-a0-1b2wfr"


def supports_local_motion(data: Mapping[str, Any]) -> bool:
    """Require the qualified hardware model, not the wider CV310 family."""
    return (
        str(data.get("device_sub_category", "")).strip().casefold().removeprefix("cs-")
        == AIR_HUSKY_MODEL
    )


def _private_ipv4(value: str) -> str:
    address = IPv4Address(value.strip())
    if (
        not address.is_private
        or address.is_loopback
        or address.is_unspecified
        or address.is_multicast
        or address.is_reserved
    ):
        raise ValueError("Expected a private unicast IPv4 address")
    return str(address)


@dataclass(frozen=True, slots=True)
class LocalMotionConfig:
    """One explicitly selected camera and one dedicated HA bind endpoint."""

    serial: str
    bind_host: str
    camera_host: str
    port: int

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> LocalMotionConfig:
        """Validate both the form submission and restored options before binding."""
        serial, bind_host, camera_host, port = (
            options.get(key) for key in ("serial", "bind_host", "camera_host", "port")
        )
        if (
            not isinstance(serial, str)
            or re.fullmatch(r"[A-Za-z0-9]{9}", serial) is None
            or not isinstance(bind_host, str)
            or not isinstance(camera_host, str)
            or type(port) is not int
            or not 1024 <= port <= 65535
        ):
            raise ValueError("Invalid local motion configuration")
        bind_host, camera_host = _private_ipv4(bind_host), _private_ipv4(camera_host)
        if bind_host == camera_host:
            raise ValueError("Listener and camera addresses must be distinct")
        return cls(serial, bind_host, camera_host, port)

    def as_options(self) -> dict[str, Any]:
        """Return a serializable copy of the saved settings."""
        return asdict(self)


class LocalMotion:
    """Own the listener and quiet timer for a single loaded config entry."""

    def __init__(self, entry_id: str, config: LocalMotionConfig) -> None:
        """Initialize the entry-scoped receiver and its inactive state."""
        self.config = config
        self.signal = f"{DOMAIN}_local_motion_{entry_id}"
        self.available = False
        self.is_on = False
        self._stopped = False
        self._cancel_hold: Callable[[], None] | None = None
        self._listener: LanAlarmListener | None = None

    async def async_start(self, notify: Callable[[], None]) -> None:
        """Start without making a failed LAN bind a cloud setup failure."""

        @callback
        def on_alarm(event: LanAlarmEvent) -> None:
            if (
                not self.available
                or event.device_serial != self.config.serial
                or event.channel != 1
                or event.kind != "motion"
            ):
                return
            if self._cancel_hold is not None:
                self._cancel_hold()

            @callback
            def clear_motion() -> None:
                self._cancel_hold = None
                if self.available:
                    self.is_on = False
                    notify()

            self._cancel_hold = (
                asyncio.get_running_loop()
                .call_later(MOTION_HOLD_SECONDS, clear_motion)
                .cancel
            )
            if not self.is_on:
                self.is_on = True
                notify()

        if self._stopped:
            return
        try:
            self._listener = LanAlarmListener(
                bind_host=self.config.bind_host,
                port=self.config.port,
                cameras={self.config.camera_host: self.config.serial},
                on_event=on_alarm,
            )
            await self._listener.start()
        except (OSError, ValueError) as err:
            _LOGGER.warning(
                "Cannot start EZVIZ local motion listener (%s); check the LAN "
                "addresses and port, then reload the integration",
                type(err).__name__,
            )
        else:
            if not self._stopped:
                self.available = True
                notify()

    async def async_stop(self) -> None:
        """Ignore late uploads, cancel the hold and release the socket."""
        self._stopped = True
        self.available = self.is_on = False
        if self._cancel_hold is not None:
            self._cancel_hold()
            self._cancel_hold = None
        if self._listener is not None:
            await self._listener.close()
            self._listener = None


class EzvizLocalMotionSensor(EzvizEntityIdMixin, BinarySensorEntity):
    """A local-only motion observation, independent of cloud availability."""

    _attr_device_class = BinarySensorDeviceClass.MOTION
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "local_motion"

    def __init__(self, motion: LocalMotion) -> None:
        """Associate the sensor with the existing camera device."""
        self._motion = motion
        serial = motion.config.serial
        self._attr_unique_id = f"{serial}_local_motion"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, serial)})

    @property
    @override
    def available(self) -> bool:
        """Report whether the receiver is listening, not camera liveness."""
        return self._motion.available

    @property
    @override
    def is_on(self) -> bool:
        """Return the last motion state within the hold period."""
        return self._motion.is_on

    @override
    async def async_added_to_hass(self) -> None:
        """Subscribe to the current owner, with automatic removal on unload."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass, self._motion.signal, self.async_write_ha_state
            )
        )
