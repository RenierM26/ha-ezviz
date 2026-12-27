"""Keep a picture's channel and layout together until SDK selection."""

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import override

from pyezvizapi import ImageRecord
from pyezvizapi.devices.images import decode_image_records, select_alarm_image

type AlarmRecords = tuple[ImageRecord, ...]


def decode_alarm_records(content: bytes, password: str | None) -> AlarmRecords:
    """Decode a whole alarm once, before applying any viewer's channel selection."""
    return decode_image_records(content, password, preserve_zero_channel=True)


def _same_value(left: object, right: object) -> bool:
    """Compare the JSON types the SDK validates, not Python's numeric aliases."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same_value(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_value(a, b) for a, b in zip(left, right, strict=True)
        )
    return left == right


@dataclass(frozen=True, slots=True, eq=False)
class AlarmPicture:
    """Only the SDK selection inputs for one picture, never the entire event."""

    channel: object
    customer_info: object = field(repr=False, default=None)

    @override
    def __eq__(self, other: object) -> bool:
        """Treat invalid channel types as a change even at a reused URL."""
        return (
            isinstance(other, AlarmPicture)
            and _same_value(self.channel, other.channel)
            and _same_value(self.customer_info, other.customer_info)
        )

    @classmethod
    def from_push(cls, ext: Mapping[str, object]) -> AlarmPicture | None:
        """Preserve the raw layout for the SDK, including Channel-99's CSV slot."""
        info = ext.get("customerInfo")
        alternate = ext.get("media_url_alt2")
        if info is None and isinstance(alternate, str) and 0 < len(alternate) <= 65536:
            try:
                decoded = base64.b64decode(alternate, validate=True).decode()
            except ValueError:
                pass
            else:
                if decoded.lstrip().startswith("{"):
                    info = decoded
        if "channel_no" not in ext and info is None:
            return None
        return cls(ext.get("channel_no"), info)

    def select(self, records: AlarmRecords, channel: int) -> bytes | None:
        """Select this lens off-loop, without a positional retry."""
        # A single untagged view needs positive source attribution. Zero is
        # only a provisional primary, never an alias for another push channel.
        untagged = len(records) == 1 and records[0].channel_id is None
        if (untagged or (channel == 0 and self.channel is not None)) and (
            type(self.channel) not in (int, str)
            or self.channel not in (channel, str(channel))
        ):
            return None
        return select_alarm_image(
            records,
            {
                "channel": channel,
                "ext": {"customerInfo": self.customer_info},
            },
        )
