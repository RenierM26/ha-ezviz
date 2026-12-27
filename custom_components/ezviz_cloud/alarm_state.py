"""Order polled and pushed alarm images without depending on Home Assistant."""

from collections import OrderedDict
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, timezone, tzinfo
import re
from typing import Any

from .alarm_images import AlarmPicture

# URL, explicit push-channel provenance, and download/cache generation.
type ChannelImageSource = tuple[str, bool, str | int | None]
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
    if type(value) is not int and not isinstance(value, str):
        return None
    try:
        if isinstance(value, str) and not value.isdecimal():
            return _in_zone(datetime.fromisoformat(value), zone)
        epoch = int(value)
        if epoch <= 0:
            return None
        return datetime.fromtimestamp(epoch / 1000 if epoch >= 10**12 else epoch, UTC)
    except ValueError, OverflowError, OSError:
        # Invalid or out-of-range device times cannot establish image order.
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


def image_timezones(
    cameras: Mapping[str, Mapping[str, Any]], zones: Mapping[str, tzinfo]
) -> dict[str, tzinfo]:
    """Restrict image ordering to camera clocks the SDK actually uses."""
    # SDK 3 only parses named zones containing a slash. Even if HA can
    # resolve an abbreviation such as EST, the poll may use host time.
    image_zones: dict[str, tzinfo] = {}
    for serial, data in cameras.items():
        value = data.get("cam_timezone")
        if serial in zones and isinstance(value, str) and "/" in value:
            image_zones[serial] = zones[serial]
        elif (offset := _image_offset(value)) is not None:
            image_zones[serial] = offset
    return image_zones


@dataclass(frozen=True, slots=True)
class PushObservation:
    """One push's original clock, comparable instant and inventory baseline."""

    serial: str = field(repr=False)
    original_time: datetime | None
    source_time: datetime | None
    poll_time: datetime | None
    message_id: str | None = field(repr=False)


@dataclass(frozen=True, slots=True)
class AcceptedMotion:
    """Selection data for the overlay and whether unchanged fields need a refresh."""

    picture: AlarmPicture | None
    revision_changed: bool


class AlarmState:
    """Account-local image histories and independent motion-trigger identities."""

    def __init__(self) -> None:
        """Start without clock evidence or previously delivered alarms."""
        self.channel_images: dict[tuple[str, str], PushedChannelImage] = {}
        self._image_zones: dict[str, tzinfo] = {}
        self._motion_pushes: dict[str, MotionSource] = {}
        self._motion_image_revision = 0
        self._motion_triggers: OrderedDict[_MotionKey, _MotionKey] = OrderedDict()
        self._motion_instants: set[_MotionKey] = set()
        self._channel_image_revision = 0

    def accept_poll(
        self,
        cameras: Mapping[str, Mapping[str, Any]],
        zones: dict[str, tzinfo],
        valid_channels: set[tuple[str, str]],
    ) -> None:
        """Advance both histories at refresh, pruning absent cameras and lenses."""
        self._image_zones = zones
        self._motion_pushes = {
            serial: self._track_poll_clock(serial, cameras[serial], push)
            for serial, push in self._motion_pushes.items()
            if serial in cameras
        }
        self.channel_images = {
            key: self._track_poll_clock(key[0], cameras[key[0]], value)
            for key, value in self.channel_images.items()
            if key in valid_channels
        }

    def _track_poll_clock[T: (MotionSource, PushedChannelImage)](
        self, serial: str, row: Mapping[str, Any], pushed: T
    ) -> T:
        """Record a poll takeover at refresh, independently of image readers."""
        if pushed.superseded:
            return pushed
        stamp = _image_time(row.get("last_alarm_time"), self._image_zones.get(serial))
        url = row.get("last_alarm_pic")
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

    def last_motion_source(self, serial: str, row: Mapping[str, Any]) -> MotionSource:
        """Match polls in camera time without losing a newer push to a stale poll."""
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
        self, serial: str, channel_key: str, data: Mapping[str, Any]
    ) -> tuple[ChannelImageSource, ...]:
        """Order poll and push candidates; decoding still has to verify the lens."""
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

        if pushed.superseded or _poll_advanced(
            _image_time(generation, self._image_zones.get(serial)), pushed
        ):
            return polled, observed
        return observed, polled

    def observe_push(
        self, serial: str, ext: Mapping[str, Any], poll: Mapping[str, Any]
    ) -> PushObservation:
        """Normalize once for both camera and lens, never from an earlier overlay."""
        zone = self._image_zones.get(serial)
        original = _image_time(ext.get("time"))
        stamp = _in_zone(original, zone)
        poll_time = _image_time(poll.get("last_alarm_time"), zone)
        message_id = ext.get("msgId")
        if not isinstance(message_id, str) or not message_id.strip():
            message_id = None
        return PushObservation(serial, original, stamp, poll_time, message_id)

    def accept_channel_image(
        self, push: PushObservation, channel_key: str, url: str
    ) -> None:
        """Order a lens independently of the camera and event delivery."""
        key = (push.serial, channel_key)
        previous = self.channel_images.get(key)
        # The same event ID and URL may appear again at a later time.
        if (
            previous is not None
            and not previous.superseded
            and push.message_id is not None
            and previous.message_id == push.message_id
            and previous.url == url
            and previous.original_time == push.original_time
        ):
            return
        ids = _next_image_ids(
            push.source_time,
            push.original_time,
            previous,
            message_id=push.message_id,
            url=url,
        )
        if ids is None:
            return
        self._channel_image_revision += 1
        self.channel_images[key] = PushedChannelImage(
            url,
            self._channel_image_revision,
            source_time=push.source_time,
            poll_time=push.poll_time,
            original_time=push.original_time,
            message_id=push.message_id,
            image_ids=ids,
        )

    def accept_motion(
        self,
        push: PushObservation,
        current: Mapping[str, Any],
        ext: Mapping[str, Any],
        alert: object,
    ) -> AcceptedMotion | None:
        """Reject stale images or advance the Last Motion revision for a new alarm."""
        serial, message_id = push.serial, push.message_id
        original, stamp = push.original_time, push.source_time
        zone = self._image_zones.get(serial)
        previous_motion = self._motion_pushes.get(serial)
        motion_ids = _next_image_ids(
            stamp,
            original,
            previous_motion,
            message_id=message_id,
            url=ext["image"],
        )
        if motion_ids is None:
            return None
        picture = AlarmPicture.from_push(ext)
        # A legacy picture-only row can receive lens layout metadata without
        # an alarm on either side. Never use that fallback for an actual alarm,
        # even if the incoming message lacks both its ID and its type.
        if _older(stamp, _image_time(current.get("last_alarm_time"), zone)) and (
            "Motion_Trigger" in current
            or current.get("last_alarm_type_code") is not None
            or current.get("last_alarm_type_name") is not None
            or ext.get("msgId")
            or ext.get("alert_type_code") is not None
            or alert
            or picture is None
            or picture.customer_info is None
        ):
            return None
        # Local cache generations can coincide across lenses. Only reuse an
        # in-flight decode for the same alarm, URL and channel/layout metadata.
        if (
            previous_motion is not None
            and not previous_motion.superseded
            and previous_motion.url == ext["image"]
            and previous_motion.picture == picture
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
            poll_time=push.poll_time,
            original_time=original,
            message_id=message_id,
            image_ids=motion_ids,
            revision=revision,
        )
        return AcceptedMotion(
            picture, previous_motion is None or previous_motion.revision != revision
        )

    def motion_replayed(self, push: PushObservation) -> bool:
        """Record a motion trigger under its camera time and equivalent instant."""
        serial, message_id = push.serial, push.message_id
        original, stamp = push.original_time, push.source_time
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
