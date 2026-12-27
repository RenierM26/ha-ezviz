"""Provides the ezviz DataUpdateCoordinator."""

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Coroutine, Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
import logging
import re
from secrets import token_urlsafe
from time import monotonic
from typing import TYPE_CHECKING, Any, override

from pyezvizapi import DevicePollOptions, DeviceSnapshot
from pyezvizapi.client import EzvizClient
from pyezvizapi.cloud.deadline import request_deadline
from pyezvizapi.constants import DeviceSwitchType
from pyezvizapi.devices.channels import (
    camera_channel_notification,
    camera_channels,
    resolve_camera_channel,
)
from pyezvizapi.devices.intercom_events import intercom_event_type
from pyezvizapi.devices.observation import camera_switch_states
from pyezvizapi.devices.snapshot import DeviceKind, DeviceState
from pyezvizapi.exceptions import (
    EzvizAuthTokenExpired,
    EzvizAuthVerificationCode,
    HTTPError,
    InvalidURL,
    PyEzvizError,
)
from pyezvizapi.push.notifications import summarize_notification

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .alarm_images import AlarmPicture
from .const import DOMAIN
from .credentials import CameraCredentials
from .errors import request_error
from .intercom_events import IntercomEvents, event_zones
from .local import LocalDevice
from .local_rtsp import read_local_rtsp, write_local_rtsp
from .setting_writes import SettingWrites
from .workers import create_critical_task, create_executor_task

if TYPE_CHECKING:
    from .runtime import EzvizConfigEntry
_LOGGER = logging.getLogger(__name__)


# URL, explicit push-channel provenance, and download/cache generation.
type ChannelImageSource = tuple[str, bool, str | int | None]
type _ImageRecord = tuple[str, str] | tuple[str, str, str]
type _MotionKey = tuple[str, str, datetime]

_MAX_IMAGE_IDS = 64


@dataclass(frozen=True, slots=True)
class _ImageIds:
    """Bounded IDs at one push timestamp, local to one camera or lens."""

    recent: tuple[str, ...] = ()
    retired: frozenset[str] = frozenset()

    def record(self, message_id: str | None) -> _ImageIds | None:
        """Allow fresh IDs without reviving pictures already replaced by a poll."""
        if message_id is None:
            return self
        if message_id in self.retired:
            return None
        recent = tuple(dict.fromkeys((message_id, *self.recent)))[:_MAX_IMAGE_IDS]
        return _ImageIds(recent, self.retired.intersection(recent))

    def supersede(self) -> _ImageIds:
        """Retire all IDs seen at this time, not just the most recent delivery."""
        return _ImageIds(self.recent, frozenset(self.recent))


@dataclass(frozen=True, slots=True)
class PushedChannelImage:
    """A lens-tagged image and the poll watermark when it arrived."""

    url: str = field(repr=False)
    revision: int
    source_time: datetime | None
    poll_time: datetime | None
    original_time: datetime | None
    message_id: str | None = field(repr=False)
    superseded: bool = False
    image_ids: _ImageIds = field(default_factory=_ImageIds, repr=False)


@dataclass(frozen=True, slots=True)
class MotionSource:
    """A Last Motion URL and the selection metadata for this alarm only."""

    url: str | None = field(repr=False)
    source_time: datetime | None
    picture: AlarmPicture | None = None
    poll_time: datetime | None = None
    original_time: datetime | None = None
    message_id: str | None = field(default=None, repr=False)
    superseded: bool = False
    image_ids: _ImageIds = field(default_factory=_ImageIds, repr=False)
    revision: int = 0


def _image_offset(value: object) -> tzinfo | None:
    """Match SDK 3's explicit camera offsets, never its host-local fallback."""
    if type(value) is int and abs(value) < 86_400:
        # The SDK distinguishes hours, minutes and seconds by magnitude.
        if abs(value) <= 14:
            minutes = value * 60
        elif abs(value) <= 1440:
            minutes = value
        else:
            minutes = int(value / 60)
    elif isinstance(value, str) and len(value) <= 128:
        match = re.fullmatch(
            r"(?:UTC|GMT)?([+-]?)([0-9]{1,2})(?::?([0-5][0-9]))?",
            value.strip().upper(),
        )
        if match is None:
            return None
        sign, hours, minute = match.groups()
        minutes = (int(hours) * 60 + int(minute or 0)) * (-1 if sign == "-" else 1)
    else:
        return None
    if abs(minutes) >= 1440:
        return None
    return timezone(timedelta(minutes=minutes))


def _image_time(value: object, zone: tzinfo | None = None) -> datetime | None:
    """Keep wall times naive unless given a zone; canonicalize instants to UTC."""
    try:
        if isinstance(value, str) and not value.isdecimal():
            stamp = datetime.fromisoformat(value)
            return _in_zone(stamp, zone)
        if type(value) is int or isinstance(value, str):
            epoch = int(value)
            if epoch > 0:
                return datetime.fromtimestamp(
                    epoch / 1000 if epoch >= 10**12 else epoch, UTC
                )
    except ValueError, OverflowError, OSError:
        pass
    return None


def _in_zone(stamp: datetime | None, zone: tzinfo | None) -> datetime | None:
    """Only attach a timezone supported by the SDK at the time of observation."""
    if stamp is None:
        return None
    try:
        if stamp.tzinfo is None:
            if zone is None:
                return stamp
            stamp = stamp.replace(tzinfo=zone)
        return stamp.astimezone(UTC)
    except OverflowError, ValueError:
        return None


def _comparable(
    first: datetime | None, second: datetime | None, *, same_source: bool = False
) -> bool:
    """Unzoned wall times can only be ordered within the same device stream.

    Without a camera zone the SDK can render a poll in host time, while
    a push still uses the camera's wall clock. Never compare those directly.
    """
    if first is None or second is None:
        return False
    if first.tzinfo is None or second.tzinfo is None:
        return same_source and first.tzinfo is None and second.tzinfo is None
    return True


def _older(
    stamp: datetime | None, previous: datetime | None, *, same_source: bool = False
) -> bool:
    """Only order two known times on the same timeline; equal times can enrich."""
    return (
        stamp is not None
        and previous is not None
        and _comparable(stamp, previous, same_source=same_source)
        and stamp < previous
    )


def _next_image_ids(
    stamp: datetime | None,
    original: datetime | None,
    previous: MotionSource | PushedChannelImage | None,
    *,
    message_id: str | None,
    url: str,
) -> _ImageIds | None:
    """Return the next history, or None for an older or superseded image."""
    if previous is None:
        return _ImageIds().record(message_id)
    if _comparable(stamp, previous.source_time):
        if _older(stamp, previous.source_time):
            return None
    elif _older(original, previous.original_time, same_source=True):
        return None

    if (original is not None and original == previous.original_time) or (
        stamp is not None and stamp == previous.source_time
    ):
        # A signed URL can change on replay. Only use the URL as a fallback
        # when neither delivery has an ID.
        if (
            previous.superseded
            and message_id is None
            and previous.message_id is None
            and url == previous.url
        ):
            return None
        return previous.image_ids.record(message_id)
    return _ImageIds().record(message_id)


def _poll_advanced(
    stamp: datetime | None, pushed: MotionSource | PushedChannelImage
) -> bool:
    """Compare unrelated clocks only to their own last observation."""
    baseline = pushed.source_time
    if not _comparable(stamp, baseline):
        baseline = pushed.poll_time
    return stamp is not None and (
        baseline is None or _older(baseline, stamp, same_source=True)
    )


class EzvizDataUpdateCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Class to manage fetching EZVIZ data."""

    data: dict[str, dict[str, Any]]

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        config_entry: EzvizConfigEntry | None,
        api: EzvizClient,
        api_timeout: int,
    ) -> None:
        """Initialize global EZVIZ data updater."""
        self.ezviz_client = api
        self._api_timeout = api_timeout
        self.credentials = CameraCredentials(hass, config_entry, self)
        self.settings = SettingWrites(self)
        self.intercom_events = IntercomEvents(self)
        self._local_devices: dict[str, LocalDevice] = {}
        self._local_rtsp_coordinators: dict[str, LocalRtspCoordinator] = {}
        self._update_lock = asyncio.Lock()
        self._poll_future: asyncio.Future[DeviceSnapshot] | None = None
        self.inventory_snapshot: DeviceSnapshot | None = None
        self.camera_alarm_lights: dict[str, bool | None] = {}
        self.camera_switch_states: dict[str, dict[int, bool | None]] = {}
        self.inventory_data: dict[str, dict[str, Any]] = {}
        self._closing = False
        self._channel_image_batches: OrderedDict[tuple[Any, ...], dict[str, bytes]] = (
            OrderedDict()
        )
        self._image_downloads: dict[tuple[Any, ...], asyncio.Task] = {}
        self.image_records: OrderedDict[str, _ImageRecord] = OrderedDict()
        self._image_references: dict[_ImageRecord, str] = {}
        self.channel_images: dict[tuple[str, str], PushedChannelImage] = {}
        self._image_zones: dict[str, tzinfo] = {}
        self._motion_pushes: dict[str, MotionSource] = {}
        self._motion_image_revision = 0
        self._motion_triggers: OrderedDict[_MotionKey, _MotionKey] = OrderedDict()
        self._motion_instants: set[_MotionKey] = set()
        self._channel_image_revision = 0
        self._channel_notification_ids: OrderedDict[tuple[str, str, str], None] = (
            OrderedDict()
        )
        self._action_futures: set[asyncio.Future] = set()
        self._close_task: asyncio.Task | None = None
        self._close_succeeded = False
        update_interval = timedelta(seconds=30)

        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=update_interval,
        )

    @override
    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Fetch data from EZVIZ."""
        async with self._update_lock:
            return await self._async_fetch_inventory()

    async def _async_fetch_inventory(self) -> dict[str, dict[str, Any]]:
        """Serialize complete poll acceptance, including timed-out worker reuse."""
        try:
            if self._closing:
                raise UpdateFailed("EZVIZ coordinator is shutting down")
            if self._poll_future is None or self._poll_future.done():
                self._poll_future = create_executor_task(self.hass, self._poll_sync)
                self._poll_future.add_done_callback(_retrieve_worker_error)
            async with asyncio.timeout(self._api_timeout):
                result = await asyncio.shield(self._poll_future)
            if self._closing:
                raise UpdateFailed("EZVIZ coordinator is shutting down")
            (
                inventory,
                cameras,
                zones,
                image_zones,
                switch_states,
            ) = await self.async_execute(_project_snapshot, result)
            self.inventory_snapshot = result
            self.inventory_data = inventory
            self.camera_switch_states = switch_states
            self.camera_alarm_lights = {
                serial: states.get(DeviceSwitchType.ALARM_LIGHT.value)
                for serial, states in switch_states.items()
            }
            self._image_zones = image_zones
            self._motion_pushes = {
                serial: self._track_poll_clock(serial, push)
                for serial, push in self._motion_pushes.items()
                if serial in cameras
            }
            valid_channels = {
                (serial, channel.key)
                for serial, data in cameras.items()
                for channel in camera_channels(data)
            }
            self.channel_images = {
                key: self._track_poll_clock(key[0], value)
                for key, value in self.channel_images.items()
                if key in valid_channels
            }
            self.intercom_events.snapshot(result, zones)

        except (EzvizAuthTokenExpired, EzvizAuthVerificationCode) as error:
            raise ConfigEntryAuthFailed from error

        except (InvalidURL, HTTPError, PyEzvizError, OSError, TimeoutError) as error:
            raise UpdateFailed(str(request_error("Poll devices", error))) from error
        else:
            return cameras

    @property
    def poll_in_flight(self) -> bool:
        """Return whether an owned inventory worker is still running."""
        return self._poll_future is not None and not self._poll_future.done()

    def _poll_sync(self) -> DeviceSnapshot:
        """Require the new SDK's single deadline-bound mixed-family poll."""
        return self.ezviz_client.poll_devices(
            DevicePollOptions(timeout=self._api_timeout, include_intercom_events=True)
        )

    async def async_devices_are_absent(self, serials: set[str]) -> bool:
        """Check account membership without using the cached device state."""
        deadline = monotonic() + self._api_timeout
        try:
            async with asyncio.timeout(self._api_timeout), self._update_lock:
                return await self.async_execute(
                    self._devices_are_absent, serials, deadline
                )
        except HomeAssistantError, InvalidURL, HTTPError, PyEzvizError, OSError:
            # An unavailable account is not evidence that a device was removed.
            return False

    def _devices_are_absent(self, serials: set[str], deadline: float) -> bool:
        """Require a complete, well-formed SDK inventory before removing devices."""
        with request_deadline(deadline):
            devices = self.ezviz_client.get_device(strict=True)
        return all(device["deviceSerial"] not in serials for device in devices)

    def image_reference(self, record: _ImageRecord) -> str | None:
        """Resolve a registered image without authorizing it or renewing its lifetime."""
        return self._image_references.get(record)

    def register_image(
        self, serial: str, url: str, channel_key: str | None = None
    ) -> str:
        """Remember only SDK-provided images in a bounded account-local registry."""
        if serial not in (self.data or {}):
            raise ValueError("Unknown camera")
        if channel_key is not None:
            resolve_camera_channel(self.data[serial], channel_key)
        record: _ImageRecord = (
            (serial, url) if channel_key is None else (serial, url, channel_key)
        )
        if (reference := self.image_reference(record)) is not None:
            return reference
        reference = token_urlsafe(24)
        self.image_records[reference] = record
        self._image_references[record] = reference
        if len(self.image_records) > 1024:
            _, expired = self.image_records.popitem(last=False)
            del self._image_references[expired]
        return reference

    def local_device(self, serial: str) -> LocalDevice:
        """Share one local execution lock across a camera's local control families."""
        if serial not in self._local_devices:
            self._local_devices[serial] = LocalDevice(self, serial)
        return self._local_devices[serial]

    def local_rtsp_coordinator(self, serial: str) -> LocalRtspCoordinator:
        """Share one observed RTSP state owner between entities and options flows."""
        if self._closing:
            raise HomeAssistantError("EZVIZ coordinator is shutting down")
        if serial not in self._local_rtsp_coordinators:
            self._local_rtsp_coordinators[serial] = LocalRtspCoordinator(self, serial)
        return self._local_rtsp_coordinators[serial]

    def device_data(self, serial: str) -> dict[str, Any]:
        """Use the camera push projection, otherwise the detached inventory view."""
        return (self.data or {}).get(serial, self.inventory_data.get(serial, {}))

    def devices_of_kind(self, kind: DeviceKind | None) -> dict[str, DeviceState]:
        """Selectors are cached views, not additional SDK/network calls."""
        if self.inventory_snapshot is None:
            return {}
        return self.inventory_snapshot.select(kind)

    def device_state(self, serial: str) -> DeviceState | None:
        """Return accepted SDK state, never the partial camera push overlay."""
        if self.inventory_snapshot is None:
            return None
        return self.inventory_snapshot.devices.get(serial)

    def device_is_current(self, serial: str) -> bool:
        """Missing or failed device rendering never inherits stale online state."""
        if self.inventory_snapshot is None:
            return False
        health = self.inventory_snapshot.health.get(serial)
        return health is not None and health.present and health.current

    async def async_execute(self, func: Any, *args: Any) -> Any:
        """Keep new inventory command workers owned across cancellation/unload."""
        if self._closing:
            raise HomeAssistantError("EZVIZ coordinator is shutting down")
        future = create_executor_task(self.hass, func, *args)
        self._action_futures.add(future)
        future.add_done_callback(self._action_futures.discard)
        future.add_done_callback(_retrieve_worker_error)
        result = await asyncio.shield(future)
        if self._closing:
            raise HomeAssistantError("EZVIZ coordinator is shutting down")
        return result

    async def async_execute_owned(
        self, operation: Callable[[], Coroutine[Any, Any, Any]]
    ) -> Any:
        """Own a complete side-effect/commit operation, not only its SDK worker."""
        if self._closing:
            raise HomeAssistantError("EZVIZ coordinator is shutting down")
        task = create_critical_task(
            self.hass, operation(), "EZVIZ credential operation"
        )
        self._action_futures.add(task)
        task.add_done_callback(self._action_futures.discard)
        task.add_done_callback(_retrieve_worker_error)
        return await asyncio.shield(task)

    async def async_channel_image_batch(
        self,
        key: tuple[Any, ...],
        operation: Callable[[], Coroutine[Any, Any, tuple[dict[str, bytes], bool]]],
    ) -> dict[str, bytes]:
        """Retain verified batches, including those missing the requested lens."""
        if key in self._channel_image_batches:
            self._channel_image_batches.move_to_end(key)
            return self._channel_image_batches[key]
        result, cacheable = await self.async_image_download(key, operation)
        if (
            not self.shutting_down
            and cacheable
            and sum(map(len, result.values())) <= 4 * 1024 * 1024
        ):
            self._channel_image_batches[key] = result
            if len(self._channel_image_batches) > 8:
                self._channel_image_batches.popitem(last=False)
        return result

    async def async_image_download(
        self, key: tuple[Any, ...], operation: Callable[[], Coroutine[Any, Any, Any]]
    ) -> Any:
        """Share in-flight cloud image downloads."""
        if self._closing:
            raise HomeAssistantError("EZVIZ coordinator is shutting down")
        if key not in self._image_downloads:
            task = create_critical_task(self.hass, operation(), "EZVIZ image download")
            self._image_downloads[key] = task
            self._action_futures.add(task)

            def finished(future: asyncio.Task) -> None:
                self._image_downloads.pop(key, None)
                self._action_futures.discard(future)
                _retrieve_worker_error(future)

            task.add_done_callback(finished)
        return await asyncio.shield(self._image_downloads[key])

    @property
    def shutting_down(self) -> bool:
        """Expose the owned-worker shutdown boundary to image/action adapters."""
        return self._closing

    def begin_shutdown(self) -> None:
        """Reject new polling work before waiting for optional push cleanup."""
        self._closing = True
        self.intercom_events.close()
        if task := self.settings.close():
            self._action_futures.add(task)

    async def async_close(self) -> None:
        """Keep HTTP session ownership until the last polling worker has finished."""
        self.begin_shutdown()
        if self._close_task is None or (
            self._close_task.done() and not self._close_succeeded
        ):
            self._close_task = create_critical_task(
                self.hass, self._async_finish_close(), "EZVIZ HTTP cleanup"
            )
        await asyncio.shield(self._close_task)

    async def _async_finish_close(self) -> None:
        for local in tuple(self._local_rtsp_coordinators.values()):
            await local.async_shutdown()
        pending = tuple(self._action_futures)
        if self._poll_future is not None:
            pending += (self._poll_future,)
        if pending:
            await asyncio.gather(
                *(asyncio.shield(future) for future in pending), return_exceptions=True
            )
        await self.hass.async_add_executor_job(self.ezviz_client.close_session)
        self._close_succeeded = True

    def _poll_image_time(self, serial: str) -> datetime | None:
        """Read the last inventory timestamp, not the MQTT overlay."""
        return _image_time(
            self.inventory_data.get(serial, {}).get("last_alarm_time"),
            self._image_zones.get(serial),
        )

    def _track_poll_clock[T: (MotionSource, PushedChannelImage)](
        self, serial: str, pushed: T
    ) -> T:
        """Record a poll takeover at refresh, independently of image readers."""
        if pushed.superseded:
            return pushed
        stamp = self._poll_image_time(serial)
        url = self.inventory_data[serial].get("last_alarm_pic")
        if url and _poll_advanced(stamp, pushed):
            # A matching unzoned poll confirms the picture, not a new alarm.
            if stamp == pushed.source_time and url == pushed.url:
                return replace(pushed, poll_time=stamp)
            return replace(
                pushed, superseded=True, image_ids=pushed.image_ids.supersede()
            )
        if (
            stamp is not None
            and pushed.poll_time is not None
            and not _comparable(stamp, pushed.poll_time, same_source=True)
        ):
            # The clock switch is not evidence of progress. Subsequent polls
            # on this new clock must still be able to supersede the picture.
            return replace(pushed, poll_time=stamp)
        return pushed

    def last_motion_source(self, serial: str) -> MotionSource:
        """Match polls in camera time without losing a newer push to a stale poll."""
        row = self.device_data(serial)
        url = row.get("last_alarm_pic")
        row_time = _image_time(
            row.get("last_alarm_time"), self._image_zones.get(serial)
        )
        pushed = self._motion_pushes.get(serial)
        if pushed is not None and not pushed.superseded:
            push_time = pushed.source_time
            # A matching picture can retain its layout without ordering the
            # two clocks. A different URL at the same time must not inherit it.
            if row_time is not None and row_time == push_time and url == pushed.url:
                return pushed
            if _older(row_time, push_time) or (
                not _comparable(row_time, push_time)
                and not _poll_advanced(row_time, pushed)
            ):
                return pushed
        return MotionSource(url, row_time, row.get("last_alarm_picture"))

    def channel_image_sources(
        self, serial: str, channel_key: str
    ) -> tuple[ChannelImageSource, ...]:
        """Order poll and push candidates; decoding still has to verify the lens."""
        data = self.inventory_data.get(serial, {})
        url, generation = data.get("last_alarm_pic"), data.get("last_alarm_time")
        polled: ChannelImageSource | None = None
        if isinstance(url, str) and url:
            polled = (
                url,
                False,
                generation if type(generation) in (str, int) else None,
            )
        pushed = self.channel_images.get((serial, channel_key))
        if pushed is None:
            return (polled,) if polled is not None else ()
        observed = (pushed.url, True, pushed.revision)
        if polled is None:
            return (observed,)

        if pushed.superseded or _poll_advanced(self._poll_image_time(serial), pushed):
            return polled, observed
        return observed, polled

    def _motion_replayed(
        self,
        serial: str,
        message_id: str | None,
        original: datetime | None,
        stamp: datetime | None,
    ) -> bool:
        """Remember one trigger under both its camera time and equivalent instant."""
        if original is None or stamp is None or message_id is None:
            return False
        key = (serial, message_id, original)
        instant = (serial, message_id, stamp)
        if key in self._motion_triggers or instant in self._motion_instants:
            return True
        self._motion_triggers[key] = instant
        self._motion_instants.add(instant)
        if len(self._motion_triggers) > 1024:
            _, expired = self._motion_triggers.popitem(last=False)
            self._motion_instants.remove(expired)
        return False

    def merge_mqtt_update(self, serial: str, mqtt_data: dict) -> None:
        """Merge MQTT update data into the coordinator."""

        # Push cannot invent inventory entries or mutate an earlier snapshot.
        if self._closing or not self.data or serial not in self.data:
            return
        ext = mqtt_data.get("ext")
        if not isinstance(ext, dict):
            return
        # Already-scoped internal updates can omit IDs. If any are present,
        # require them to agree with one another and with this camera.
        identified = (
            "deviceSerial" in mqtt_data
            or "device_serial" in ext
            or "deviceSerial" in ext
        )
        if (
            identified
            and summarize_notification(mqtt_data, target_serial=serial).get("target")
            != "match"
        ):
            return
        if ext.get("channel_type", 1) not in (1, "1"):
            return
        zone = self._image_zones.get(serial)
        original = _image_time(ext.get("time"))
        stamp = _in_zone(original, zone)
        poll_time = self._poll_image_time(serial)
        message_id = ext.get("msgId")
        if not isinstance(message_id, str) or not message_id.strip():
            message_id = None
        notification = camera_channel_notification(self.data[serial], mqtt_data)
        if notification is not None:
            key = (serial, notification.channel.key)
            previous = self.channel_images.get(key)
            url = notification.image_url
            # Event delivery deduplicates by ID alone. An image may reuse
            # the ID and URL at a later time and still need a fresh download.
            if url is not None and (
                previous is None
                or previous.superseded
                or message_id is None
                or previous.message_id != message_id
                or previous.url != url
                or previous.original_time != original
            ):
                ids = _next_image_ids(
                    stamp, original, previous, message_id=message_id, url=url
                )
                if ids is not None:
                    self._channel_image_revision += 1
                    self.channel_images[key] = PushedChannelImage(
                        url,
                        self._channel_image_revision,
                        source_time=stamp,
                        poll_time=poll_time,
                        original_time=original,
                        message_id=message_id,
                        image_ids=ids,
                    )
            if notification.event_id is not None:
                event_key = (*key, notification.event_id)
                if event_key not in self._channel_notification_ids:
                    self._channel_notification_ids[event_key] = None
                    if len(self._channel_notification_ids) > 1024:
                        self._channel_notification_ids.popitem(last=False)
                    async_dispatcher_send(
                        self.hass,
                        "ezviz_cloud_channel_notification_{}_{}".format(*key),
                        notification,
                    )
        intercom_event = self.intercom_events.push(mqtt_data)
        if not ext.get("image"):
            return
        # Raw, intercom and per-lens occurrences are independent of the latest
        # device alarm. A different lens can have a new event for that lens
        # even when the device has already reported a newer alarm elsewhere.
        previous_motion = self._motion_pushes.get(serial)
        motion_ids = _next_image_ids(
            stamp,
            original,
            previous_motion,
            message_id=message_id,
            url=ext["image"],
        )
        if motion_ids is None:
            return
        picture = AlarmPicture.from_push(ext)
        current = self.data[serial]
        # A legacy picture-only row can receive lens layout metadata without
        # an alarm on either side. Never use that fallback for an actual alarm,
        # even if the incoming message lacks both its ID and its type.
        if _older(stamp, _image_time(current.get("last_alarm_time"), zone)) and (
            "Motion_Trigger" in current
            or current.get("last_alarm_type_code") is not None
            or current.get("last_alarm_type_name") is not None
            or ext.get("msgId")
            or ext.get("alert_type_code") is not None
            or mqtt_data.get("alert")
            or picture is None
            or picture.customer_info is None
        ):
            return
        # A new alarm may reuse both the URL and the lens layout. Keep its
        # identity independent of poll timestamps and motion trigger history.
        if (
            previous_motion is not None
            and not previous_motion.superseded
            and (
                original == previous_motion.original_time
                or (stamp is not None and stamp == previous_motion.source_time)
            )
            and (message_id is None or message_id in previous_motion.image_ids.recent)
        ):
            revision = previous_motion.revision
        else:
            self._motion_image_revision += 1
            revision = self._motion_image_revision

        # Legacy images without a channel/layout still carry an alarm time.
        # Keep that ordering evidence even when a poll later clears motion.
        self._motion_pushes[serial] = MotionSource(
            ext["image"],
            stamp,
            deepcopy(picture),
            poll_time=poll_time,
            original_time=original,
            message_id=message_id,
            image_ids=motion_ids,
            revision=revision,
        )
        changes = {
            "last_alarm_type_code": ext.get("alert_type_code"),
            "last_alarm_time": ext.get("time"),
            "last_alarm_pic": ext.get("image"),
            "last_alarm_picture": picture,
            "last_alarm_type_name": mqtt_data.get("alert"),
        }
        if (
            intercom_event is None
            and intercom_event_type(ext.get("alert_type_code")) is None
            and not self._motion_replayed(serial, message_id, original, stamp)
        ):
            changes["Motion_Trigger"] = True
        # The new message ID can be the only difference at the same second.
        if all(current.get(key) == value for key, value in changes.items()):
            if previous_motion is None or previous_motion.revision != revision:
                self.async_update_listeners()
            return
        snapshot = dict(self.data)
        snapshot[serial] = deepcopy(self.data[serial])
        snapshot[serial].update(deepcopy(changes))

        # Push is a partial observation, not a successful inventory poll. Keep
        # last_update_success/last_exception untouched while notifying listeners.
        self.data = snapshot
        self.async_update_listeners()


def camera_alarm_light_state(data: dict[str, Any]) -> bool | None:
    """Read channel-zero or legacy unscoped state, never a sibling lens."""
    return camera_switch_states(data).get(DeviceSwitchType.ALARM_LIGHT.value)


def _project_snapshot(
    result: DeviceSnapshot,
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, tzinfo],
    dict[str, tzinfo],
    dict[str, dict[int, bool | None]],
]:
    """Thaw once off-loop, keeping SDK command adapters detached from inventory."""
    inventory = result.as_dict()
    cameras = {
        serial: deepcopy(inventory[serial]) for serial in result.select("camera")
    }
    switch_states = {
        serial: camera_switch_states(data) for serial, data in cameras.items()
    }
    # Only image matching may use fixed offsets. Intercom event timestamps
    # still require an authoritative IANA zone for naive local times.
    zones = event_zones(inventory)
    # SDK 3 only parses named zones containing a slash. Even if HA can
    # resolve an abbreviation such as EST, the poll may use host time.
    image_zones: dict[str, tzinfo] = {}
    for serial, data in cameras.items():
        value = data.get("cam_timezone")
        if serial in zones and isinstance(value, str) and "/" in value:
            image_zones[serial] = zones[serial]
        elif (offset := _image_offset(value)) is not None:
            image_zones[serial] = offset
    return inventory, cameras, zones, image_zones, switch_states


def _retrieve_worker_error(future: asyncio.Future) -> None:
    """Retrieve late failures without cancelling a still-owned executor job."""
    if not future.cancelled():
        future.exception()


class LocalRtspCoordinator(DataUpdateCoordinator[bool]):
    """Poll one opted-in camera independently of cloud health and refreshes."""

    def __init__(self, account: EzvizDataUpdateCoordinator, serial: str) -> None:
        """Initialize an account-owned local IO lifetime and per-camera lock."""
        super().__init__(
            account.hass,
            _LOGGER,
            config_entry=account.config_entry,
            name="EZVIZ local RTSP",
            update_interval=timedelta(minutes=5),
        )
        # Optional LAN setup runs in the background; no observation exists yet.
        self.last_update_success = False
        self.account = account
        self.serial = serial
        self.device = account.local_device(serial)

    @override
    async def _async_update_data(self) -> bool:
        try:
            return await self.device.async_execute(read_local_rtsp)
        except PyEzvizError, OSError, ValueError, TypeError, KeyError:
            # Never include device responses, addresses or credential-bearing errors.
            raise UpdateFailed("Local RTSP configuration unavailable") from None

    async def async_set_enabled(
        self,
        enabled: bool,
        *,
        options: Mapping[str, Any] | None = None,
        precondition: Callable[[], Any] | None = None,
    ) -> None:
        """Own the complete write/read-back even if the service caller cancels."""

        async def operation() -> None:
            try:
                observed = await self.device.async_execute(
                    write_local_rtsp,
                    enabled,
                    options=options,
                    precondition=precondition,
                )
            except PyEzvizError, OSError, ValueError, TypeError, KeyError:
                if not self.account.shutting_down:
                    self.async_set_update_error(
                        UpdateFailed("Local RTSP change refused or not verified")
                    )
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="local_rtsp_unverified"
                ) from None
            if not self.account.shutting_down:
                self.async_set_updated_data(observed)

        await self.account.async_execute_owned(operation)
