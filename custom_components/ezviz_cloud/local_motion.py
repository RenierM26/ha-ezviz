"""Receive opt-in LAN channel-one motion without polling the cloud."""

from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from ipaddress import IPv4Address
import re
from typing import Any

from pyezvizapi.constants import DeviceCatagories
from pyezvizapi.push.lan import LanAlarmEvent, LanAlarmListener

from homeassistant.components import network
from homeassistant.components.network import util as network_util
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN

CONF_LOCAL_MOTION = "local_motion"
DEFAULT_PORT = 7200


def supports_local_motion(data: Mapping[str, Any]) -> bool:
    """Offer opt-in to mains camera candidates; this does not probe port 8000."""
    return data.get("device_category") == DeviceCatagories.CAMERA_DEVICE_CATEGORY.value


def _private_ipv4(value: str) -> str:
    address = IPv4Address(value.strip())
    if (
        not address.is_private
        or address.is_link_local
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
    bind_host = network_util.async_get_source_ip(host)
    if bind_host is None or IPv4Address(bind_host) not in (
        await network.async_get_enabled_source_ips(hass)
    ):
        raise ValueError("No enabled IPv4 route to the camera")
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


def motion_selections(value: Any) -> dict[str, dict[str, Any]]:
    """Read per-camera options, including the earlier draft's single selection."""
    if not isinstance(value, Mapping):
        return {}
    if isinstance(serial := value.get("serial"), str):
        return {serial: dict(value)}
    return {
        serial: dict(settings)
        for serial, settings in value.items()
        if isinstance(serial, str)
        and isinstance(settings, Mapping)
        and settings.get("serial") == serial
    }


def inventory_host(data: Mapping[str, Any]) -> str | None:
    """Use only a supported camera's usable address from trusted inventory."""
    if supports_local_motion(data) and isinstance(host := data.get("local_ip"), str):
        try:
            return _private_ipv4(host)
        except ValueError:
            pass
    return None


class LocalMotion:
    """Track delivery and availability for one camera, not one socket."""

    def __init__(self, entry_id: str, config: LocalMotionConfig) -> None:
        """Initialize state for a stable camera identity."""
        self.config = config
        self.signal = f"{DOMAIN}_local_motion_{entry_id}_{config.serial}"
        self.available = False
        self.received = False


class MotionReceiver:
    """Share one SDK receiver across cameras using the same HA endpoint."""

    def __init__(
        self,
        endpoint: tuple[str, int],
        motions: list[LocalMotion],
        notify: Callable[[LocalMotion, bool], None],
    ) -> None:
        """Route accepted uploads only to the corresponding available camera."""
        self.motions = {motion.config.serial: motion for motion in motions}

        @callback
        def on_alarm(event: LanAlarmEvent) -> None:
            motion = self.motions.get(event.device_serial)
            if (
                not motion
                or not motion.available
                or event.channel != 1
                or event.kind != "motion"
            ):
                return
            motion.received = True
            notify(motion, True)

        cameras = {
            motion.config.camera_host: motion.config.serial for motion in motions
        }
        if len(cameras) != len(motions):
            raise ValueError("Conflicting camera sender addresses")
        self.listener = LanAlarmListener(
            bind_host=endpoint[0], port=endpoint[1], cameras=cameras, on_event=on_alarm
        )

    async def async_stop(self) -> None:
        """Ignore late alarms and close the shared socket."""
        for motion in self.motions.values():
            motion.available = False
        await self.listener.close()
