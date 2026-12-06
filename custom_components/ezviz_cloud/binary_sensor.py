"""Support for EZVIZ binary sensors."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, override

from pyezvizapi.devices.snapshot import DetectorState, DeviceState

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .coordinator import EzvizDataUpdateCoordinator
from .entity import EzvizEntity, EzvizEntityIdMixin, EzvizInventoryEntity
from .inventory import async_add_inventory_entities
from .local_motion import LocalMotion
from .migration import migrate_unique_ids_with_coordinator
from .runtime import EzvizConfigEntry
from .utility import passes_description_gates

PARALLEL_UPDATES = 1


@dataclass(frozen=True, kw_only=True)
class EzvizBinarySensorEntityDescription(BinarySensorEntityDescription):
    """EZVIZ binary sensor description with value, capability & device-category gating."""

    value_fn: Callable[[dict[str, Any]], bool]
    supported_ext_key: str | None = None
    supported_ext_value: list[str] | None = None
    required_device_categories: tuple[str, ...] | None = None


def _is_desc_supported(
    camera_data: dict[str, Any],
    desc: EzvizBinarySensorEntityDescription,
) -> bool:
    """Return True if this binary sensor description is supported by the camera."""

    return passes_description_gates(
        camera_data,
        supported_ext_keys=desc.supported_ext_key,
        supported_ext_values=desc.supported_ext_value,
        required_device_categories=desc.required_device_categories,
        predicate=None,
    )


BINARY_SENSORS: tuple[EzvizBinarySensorEntityDescription, ...] = (
    EzvizBinarySensorEntityDescription(
        key="Motion_Trigger",
        translation_key="motion_trigger",
        device_class=BinarySensorDeviceClass.MOTION,
        value_fn=lambda d: bool(d.get("Motion_Trigger")),
    ),
    EzvizBinarySensorEntityDescription(
        key="alarm_schedules_enabled",
        translation_key="alarm_schedules_enabled",
        value_fn=lambda d: bool(d.get("alarm_schedules_enabled")),
    ),
    EzvizBinarySensorEntityDescription(
        key="encrypted",
        translation_key="encrypted",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: bool(d.get("encrypted")),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EzvizConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up EZVIZ binary sensors from coordinator data."""
    runtime = entry.runtime_data
    coordinator: EzvizDataUpdateCoordinator = runtime.coordinator
    if runtime.local_motion is not None:
        async_add_entities([EzvizLocalMotionSensor(runtime.local_motion)])

    await migrate_unique_ids_with_coordinator(
        hass=hass,
        entry=entry,
        coordinator=coordinator,
        platform_domain="binary_sensor",
        allowed_keys=tuple(desc.key for desc in BINARY_SENSORS),
    )

    async_add_inventory_entities(
        coordinator, entry, async_add_entities, "detector", detector_binary_sensors
    )

    async_add_entities(
        EzvizBinarySensor(coordinator, serial, desc)
        for serial, camera_data in coordinator.data.items()
        for desc in BINARY_SENSORS
        if _is_desc_supported(camera_data, desc)
    )


class EzvizBinarySensor(EzvizEntity, BinarySensorEntity):
    """Representation of an EZVIZ binary sensor."""

    _attr_has_entity_name = True
    entity_description: EzvizBinarySensorEntityDescription

    def __init__(
        self,
        coordinator: EzvizDataUpdateCoordinator,
        serial: str,
        description: EzvizBinarySensorEntityDescription,
    ) -> None:
        """Initialize the binary_sensor."""
        super().__init__(coordinator, serial)
        self.entity_description = description
        self._attr_unique_id = f"{serial}_{description.key}"

    @property
    @override
    def is_on(self) -> bool:
        """Return the sensor state."""
        return self.entity_description.value_fn(self.data)


DETECTOR_BINARY_SENSORS = (
    (
        "door_status",
        BinarySensorEntityDescription(
            key="door_open",
            device_class=BinarySensorDeviceClass.DOOR,
            entity_registry_enabled_default=False,
        ),
    ),
    (
        "water_leak_status",
        BinarySensorEntityDescription(
            key="water_leak",
            device_class=BinarySensorDeviceClass.MOISTURE,
            entity_registry_enabled_default=False,
        ),
    ),
)


def detector_binary_sensors(
    coordinator: EzvizDataUpdateCoordinator, serial: str, state: DeviceState
) -> list[EzvizDetectorBinarySensor]:
    """Create only observed detector binary readings."""
    return [
        EzvizDetectorBinarySensor(coordinator, serial, desc)
        for raw, desc in DETECTOR_BINARY_SENSORS
        if state.capabilities.has(raw) is True
    ]


class EzvizDetectorBinarySensor(EzvizInventoryEntity, BinarySensorEntity):
    """No truthiness conversion of vendor contact/water enums."""

    def __init__(
        self,
        coordinator: EzvizDataUpdateCoordinator,
        serial: str,
        desc: BinarySensorEntityDescription,
    ) -> None:
        """Initialize the owner and its cached dependencies."""
        super().__init__(coordinator, serial)
        self.entity_description = desc
        self._attr_unique_id = f"{serial}_{desc.key}"

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the known power state, or unknown when unavailable."""
        state = self.device_state
        if not isinstance(state, DetectorState):
            return None
        if self.entity_description.key == "door_open":
            return state.door_open
        if self.entity_description.key == "water_leak":
            return state.water_leak
        return None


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
