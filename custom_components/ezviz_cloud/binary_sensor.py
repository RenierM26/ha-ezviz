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
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .availability import device_observation_current
from .coordinator import EzvizDataUpdateCoordinator
from .entity import EzvizEntity, EzvizInventoryEntity
from .inventory import async_add_inventory_entities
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
    coordinator: EzvizDataUpdateCoordinator = entry.runtime_data.coordinator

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
    async_add_inventory_entities(
        coordinator, entry, async_add_entities, None, connectivity_entities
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


class EzvizConnectivitySensor(EzvizInventoryEntity, BinarySensorEntity):
    """Report cloud-reported online/offline, not LAN reachability."""

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator: EzvizDataUpdateCoordinator, serial: str) -> None:
        """Initialize the per-device diagnostic."""
        super().__init__(coordinator, serial)
        self._attr_unique_id = f"{serial}_connectivity"

    @property
    @override
    def available(self) -> bool:
        """A fresh explicit offline value is available; a stale value is not."""
        return device_observation_current(self.coordinator, self.serial) and (
            self.is_on is not None
        )

    @property
    @override
    def is_on(self) -> bool | None:
        """Return only the SDK's decoded status from the account poll."""
        return state.online if (state := self.device_state) is not None else None


def connectivity_entities(
    coordinator: EzvizDataUpdateCoordinator, serial: str, state: DeviceState
) -> list[EzvizConnectivitySensor]:
    """Register only devices which have reported a known cloud status."""
    return (
        [EzvizConnectivitySensor(coordinator, serial)]
        if state.online is not None and coordinator.device_is_current(serial)
        else []
    )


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
