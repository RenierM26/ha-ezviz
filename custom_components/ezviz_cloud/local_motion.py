"""Receive opt-in LAN channel-one motion without polling the cloud."""

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from ipaddress import IPv4Address
import logging
import re
from typing import Any

from pyezvizapi.constants import DeviceCatagories
from pyezvizapi.push.lan import LanAlarmEvent, LanAlarmListener

from homeassistant.components import network
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
CONF_LOCAL_MOTION = "local_motion"
DEFAULT_PORT = 7200


def supports_local_motion(data: Mapping[str, Any]) -> bool:
    """Offer opt-in to mains camera candidates; this does not probe port 8000."""
    return data.get("device_category") == DeviceCatagories.CAMERA_DEVICE_CATEGORY.value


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
        """Validate discovered addresses and restored options before binding."""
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


async def async_discover_motion(
    hass: HomeAssistant, serial: str, camera_host: Any
) -> LocalMotionConfig:
    """Choose HA's route to the discovered private camera IPv4 address."""
    if not isinstance(camera_host, str):
        raise TypeError("Camera has no LAN address")
    host = _private_ipv4(camera_host)
    bind_host = await network.async_get_source_ip(hass, target_ip=host)
    return LocalMotionConfig.from_options(
        {
            "serial": serial,
            "camera_host": host,
            "bind_host": bind_host,
            "port": DEFAULT_PORT,
        }
    )


def previous_destination(options: Mapping[str, Any]) -> tuple[str | None, int | None]:
    """Validate the saved rollback destination before using it."""
    host, port = options["previous_host"], options["previous_port"]
    if host is None and port is None:
        return None, None
    if not isinstance(host, str) or type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("Invalid saved alarm destination")
    return str(IPv4Address(host)), port


class LocalMotion:
    """Own the listener for a single loaded config entry."""

    def __init__(self, entry_id: str, config: LocalMotionConfig) -> None:
        """Initialize the entry-scoped receiver and its inactive state."""
        self.config = config
        self.signal = f"{DOMAIN}_local_motion_{entry_id}"
        self.available = False
        self.received = False
        self._stopped = False
        self._listener: LanAlarmListener | None = None

    async def async_start(self, notify: Callable[[bool], None]) -> None:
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
            self.received = True
            notify(True)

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
                notify(False)

    async def async_stop(self) -> None:
        """Ignore late uploads and release the socket."""
        self._stopped = True
        self.available = False
        if self._listener is not None:
            await self._listener.close()
            self._listener = None
