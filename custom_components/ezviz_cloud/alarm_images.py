"""Keep a picture's channel and layout together until SDK selection."""

import base64
from collections.abc import Mapping
from dataclasses import dataclass, field

from pyezvizapi.devices.images import decode_image_records, select_alarm_image


@dataclass(frozen=True, slots=True)
class AlarmPicture:
    """Only the SDK selection inputs for one picture, never the entire event."""

    channel: object
    customer_info: object = field(repr=False, default=None)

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

    def select(self, content: bytes, password: str | None, lens: int) -> bytes | None:
        """Decode the original response off-loop, without a positional retry."""
        records = decode_image_records(content, password, preserve_zero_channel=True)
        # A single untagged image belongs only to its actual source. Never
        # manufacture provenance by asking the SDK for a different lens.
        if (
            len(records) == 1
            and records[0].channel_id is None
            and (
                type(self.channel) not in (int, str)
                or self.channel not in (lens, str(lens))
            )
        ):
            return None
        return select_alarm_image(
            records,
            {
                "channel": lens,
                "ext": {"customerInfo": self.customer_info},
            },
        )
