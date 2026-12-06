"""Camera notifications, doorbell rings and access events."""

from typing import override

from pyezvizapi.devices.channels import CameraChannel, CameraChannelNotification
from pyezvizapi.devices.intercom import device_category
from pyezvizapi.devices.intercom_events import IntercomEvent
from pyezvizapi.devices.snapshot import DeviceState

from homeassistant.components.event import EventDeviceClass, EventEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .channels import (
    SIGNAL_CHANNEL_NOTIFICATION,
    async_add_channel_entities,
    channel_available,
)
from .const import DOMAIN
from .coordinator import EzvizDataUpdateCoordinator
from .entity import EzvizEntityIdMixin, EzvizInventoryEntity
from .inventory import async_add_inventory_entities
from .local_motion import LocalMotion
from .runtime import EzvizConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EzvizConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Discover device and lens event entities from the accepted SDK inventory."""
    if motions := entry.runtime_data.local_motion:
        async_add_entities(
            [EzvizLocalMotionEvent(motion) for motion in motions.values()]
        )
    async_add_inventory_entities(
        entry.runtime_data.coordinator,
        entry,
        async_add_entities,
        "camera",
        intercom_events,
    )
    coordinator = entry.runtime_data.coordinator
    async_add_channel_entities(
        coordinator,
        entry,
        async_add_entities,
        lambda serial, channel: [
            EzvizChannelNotification(coordinator, serial, channel)
        ],
        require_multiple=False,
    )


class EzvizChannelNotification(EzvizInventoryEntity, EventEntity):
    """A deduplicated received channel notification, not a motion-state guess."""

    def __init__(
        self,
        coordinator: EzvizDataUpdateCoordinator,
        serial: str,
        channel: CameraChannel,
    ) -> None:
        """Keep notifications on the physical device and the exact channel."""
        super().__init__(coordinator, serial)
        self._channel_key = channel.key
        self._attr_unique_id = f"{serial}_channel_{channel.key}_notification"
        self._attr_translation_key = "channel_notification"
        self._attr_translation_placeholders = {"channel": channel.local_index}
        self._attr_event_types = ["notification"]

    @property
    @override
    def available(self) -> bool:
        """Missing or stale metadata cannot redirect an event to another lens."""
        return channel_available(self.coordinator, self._serial, self._channel_key)

    @override
    async def async_added_to_hass(self) -> None:
        """Revoke the subscription on unload and native registry rename."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                SIGNAL_CHANNEL_NOTIFICATION.format(self._serial, self._channel_key),
                self._received,
            )
        )

    @callback
    def _received(self, notification: CameraChannelNotification) -> None:
        if self.available:
            self._trigger_event(
                "notification",
                {"code": notification.code, "source_time": notification.source_time},
            )
            self.async_write_ha_state()


def intercom_events(
    coordinator: EzvizDataUpdateCoordinator, serial: str, state: DeviceState
) -> list[EzvizIntercomEvent]:
    """Ordinary cameras and indoor monitors do not get guessed doorbell events."""
    if device_category(state.values) != "BDoorBell":
        return []
    return [
        EzvizIntercomEvent(coordinator, serial, kind)
        for kind in ("ring", "lock_unlocked")
    ]


class EzvizIntercomEvent(EzvizInventoryEntity, EventEntity):
    """Report an occurrence, never a persistent door/lock contact state."""

    def __init__(
        self, coordinator: EzvizDataUpdateCoordinator, serial: str, kind: str
    ) -> None:
        """Associate one event type with the existing device identity."""
        super().__init__(coordinator, serial)
        self._kind = kind
        self._attr_unique_id = f"{serial}_intercom_{kind}"
        self._attr_translation_key = f"intercom_{kind}"
        self._attr_event_types = [kind]
        if kind == "ring":
            self._attr_device_class = EventDeviceClass.DOORBELL

    @override
    async def async_added_to_hass(self) -> None:
        """Remove the subscription on unload and before a registry re-add."""
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.intercom_events.subscribe(self.serial, self._event)
        )

    @callback
    def _event(self, event: IntercomEvent) -> None:
        if event.event_type != self._kind:
            return
        self._trigger_event(
            event.event_type,
            {
                "event_id": event.event_id,
                "occurred_at": event.occurred_at.isoformat()
                if event.occurred_at
                else None,
                "channel": event.channel,
                "method": event.method,
            },
        )
        self.async_write_ha_state()


class EzvizLocalMotionEvent(EzvizEntityIdMixin, EventEntity):
    """A local-only motion observation, independent of cloud availability."""

    _attr_event_types = ["motion"]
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
    def extra_state_attributes(self) -> dict[str, str]:
        """Distinguish a bound receiver from verified motion delivery."""
        return {"delivery": "verified" if self._motion.received else "waiting"}

    @override
    async def async_added_to_hass(self) -> None:
        """Subscribe to the receiver for this entry."""
        await super().async_added_to_hass()
        self.async_on_remove(
            async_dispatcher_connect(self.hass, self._motion.signal, self._received)
        )

    @callback
    def _received(self, received: bool) -> None:
        if received:
            self._trigger_event("motion")
        self.async_write_ha_state()
