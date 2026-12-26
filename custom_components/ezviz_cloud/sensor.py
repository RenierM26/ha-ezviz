"""Support for EZVIZ sensors."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
import logging
import math
from typing import Any, cast, override

from pyezvizapi.constants import SupportExt
from pyezvizapi.devices.firmware import integer_code
from pyezvizapi.devices.snapshot import DeviceState

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import (
    MAX_LENGTH_STATE_STATE,
    PERCENTAGE,
    EntityCategory,
    UnitOfInformation,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .const import DOMAIN
from .coordinator import EzvizDataUpdateCoordinator
from .entity import EzvizEntity, EzvizInventoryEntity
from .inventory import async_add_camera_inventory_entities, async_add_inventory_entities
from .migration import migrate_unique_ids_with_coordinator
from .mqtt import PUSH_COUNTERS, EzvizMqttHandler
from .runtime import EzvizConfigEntry
from .utility import (
    network_type_value,
    passes_description_gates,
    sd_card_capacity_gb,
    wifi_ssid_value,
)

PARALLEL_UPDATES = 1
_LOGGER = logging.getLogger(__name__)

_PUSH_STATES = (
    "idle",
    "starting",
    "connecting",
    "connected",
    "retry_wait",
    "stopping",
    "stopped",
    "fatal",
    "disconnected",
)

_PUSH_SENSORS = (
    SensorEntityDescription(
        key="push_connection",
        translation_key="push_connection",
        device_class=SensorDeviceClass.ENUM,
        options=list(_PUSH_STATES),
    ),
    SensorEntityDescription(
        key="push_last_notification",
        translation_key="push_last_notification",
        device_class=SensorDeviceClass.TIMESTAMP,
    ),
    *(
        SensorEntityDescription(key=f"push_{key}", translation_key=f"push_{key}")
        for key in (*PUSH_COUNTERS, "reconnect_attempts")
    ),
)

type PushValues = dict[str, datetime | str | int | None]


async def _async_push_values(push: EzvizMqttHandler) -> PushValues:
    """Sample listener totals, not device telemetry or SDK session details."""
    try:
        report = await push.async_read_health()
    except Exception:  # noqa: BLE001 - Optional diagnostics must not leak errors or restart push.
        raise UpdateFailed("EZVIZ push diagnostics unavailable") from None
    state = report.get("state")
    if state == "unavailable":
        state = "disconnected"
    attempts = report.get("attempts")
    delivery = report.get("delivery", {})
    return {
        "push_connection": state if state in _PUSH_STATES else None,
        "push_last_notification": push.last_notification,
        "push_reconnect_attempts": max(0, attempts - 1)
        if attempts is not None
        else None,
        **{f"push_{key}": delivery.get(key) for key in PUSH_COUNTERS},
    }


class EzvizPushSensor(
    CoordinatorEntity[DataUpdateCoordinator[PushValues]], SensorEntity
):
    """An opt-in, entry-wide metric, independent of camera availability."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: DataUpdateCoordinator[PushValues],
        entry_id: str,
        description: SensorEntityDescription,
    ) -> None:
        """Use the account entry, never a camera serial or login name."""
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{entry_id}_{description.key}"

    @property
    @override
    def native_value(self) -> datetime | str | int | None:
        """Return only the last in-memory sample."""
        return self.coordinator.data.get(self.entity_description.key)


@dataclass(frozen=True, kw_only=True)
class EzvizSensorEntityDescription(SensorEntityDescription):
    """EZVIZ sensor with value, capability & device-category gating."""

    value_fn: Callable[[dict[str, Any]], Any]
    supported_ext_key: str | None = None
    supported_ext_value: list[str] | None = None
    required_device_categories: tuple[str, ...] | None = None
    is_supported_fn: Callable[[dict[str, Any]], bool] | None = None
    available_fn: Callable[[dict[str, Any]], bool] | None = None


def _is_desc_supported(
    camera_data: dict[str, Any],
    desc: EzvizSensorEntityDescription,
) -> bool:
    """Return True if this sensor description is supported by the camera."""

    return passes_description_gates(
        camera_data,
        supported_ext_keys=desc.supported_ext_key,
        supported_ext_values=desc.supported_ext_value,
        required_device_categories=desc.required_device_categories,
        predicate=desc.is_supported_fn,
    )


def _sd_card_status(data: dict[str, Any]) -> str | None:
    """Distinguish a reported empty slot from missing or inconsistent telemetry."""
    status = data.get("STATUS")
    if not isinstance(status, dict):
        return None
    count = status.get("diskNum")
    state = status.get("diskState")
    if type(count) is not int or not isinstance(state, str) or not state:
        return None
    if state.strip() == "-1":
        return None
    if count == 0 and set(state) == {"-"}:
        return "no_card"
    active = state.replace("-", "")
    if 0 < count == len(active) and active.isascii() and active.isdigit():
        return "normal" if set(active) == {"0"} else "other"
    return None


def _network_data(data: dict[str, Any]) -> dict[str, Any]:
    """Adapt the SDK bulb/plug Wi-Fi projection to the common metadata shape."""
    wifi = data.get("WIFI", data.get("wifiInfos"))
    return {"WIFI": wifi} if isinstance(wifi, dict) else {}


def _network_type(data: dict[str, Any]) -> str | None:
    """Use only the SDK's reported connection type."""
    value = network_type_value(_network_data(data))
    return (
        value
        if value and value.strip() and len(value) <= MAX_LENGTH_STATE_STATE
        else None
    )


def _wifi_available(data: dict[str, Any]) -> bool:
    """Only an explicit Ethernet report rules out a wireless reading."""
    return _network_type(data) != "ethernet"


def _wifi_ssid(data: dict[str, Any]) -> str | None:
    """An Ethernet report does not make a cached wireless network current."""
    if not _wifi_available(data):
        return None
    value = wifi_ssid_value(_network_data(data))
    return (
        value
        if value and value.strip() and len(value) <= MAX_LENGTH_STATE_STATE
        else None
    )


def _wifi_signal(data: dict[str, Any]) -> int | None:
    """Accept whole percentages only; zero is an actual observation."""
    if _wifi_ssid(data) is None:
        return None
    signal = integer_code(_network_data(data)["WIFI"].get("signal"))
    return signal if signal is not None and 0 <= signal <= 100 else None


NETWORK_SENSORS: tuple[EzvizSensorEntityDescription, ...] = (
    EzvizSensorEntityDescription(
        key="wifi_signal",
        translation_key="wifi_signal",
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=_wifi_signal,
        available_fn=_wifi_available,
    ),
    EzvizSensorEntityDescription(
        key="wifi_ssid",
        translation_key="wifi_ssid",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_wifi_ssid,
        available_fn=_wifi_available,
    ),
    EzvizSensorEntityDescription(
        key="network_type",
        translation_key="network_type",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_network_type,
    ),
)


SENSORS: tuple[EzvizSensorEntityDescription, ...] = (
    EzvizSensorEntityDescription(
        key="battery_level",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
        value_fn=lambda d: d.get("battery_level"),
        # Supported when battery_level is present in data
        is_supported_fn=lambda d: d.get("battery_level") is not None,
    ),
    EzvizSensorEntityDescription(
        key="sd_card_capacity",
        translation_key="sd_card_capacity",
        device_class=SensorDeviceClass.DATA_SIZE,
        entity_category=EntityCategory.DIAGNOSTIC,
        native_unit_of_measurement=UnitOfInformation.GIGABYTES,
        value_fn=sd_card_capacity_gb,
        is_supported_fn=lambda d: sd_card_capacity_gb(d) is not None,
    ),
    EzvizSensorEntityDescription(
        key="sd_card_status",
        translation_key="sd_card_status",
        device_class=SensorDeviceClass.ENUM,
        entity_category=EntityCategory.DIAGNOSTIC,
        options=["no_card", "normal", "other"],
        value_fn=_sd_card_status,
        available_fn=lambda d: _sd_card_status(d) is not None,
        is_supported_fn=lambda d: (
            str(SupportExt.SupportDisk.value) in (d.get("supportExt") or {})
            or sd_card_capacity_gb(d) is not None
        ),
    ),
    # Battery charge state derived from optionals.powerStatus
    EzvizSensorEntityDescription(
        key="battery_charge_state",
        translation_key="battery_charge_state",
        entity_category=EntityCategory.DIAGNOSTIC,
        supported_ext_key=str(SupportExt.SupportBatteryManage.value),
        supported_ext_value=["1"],
        value_fn=lambda d: {
            0: "not_charging",
            1: "charging",
            2: "full",
            3: "no_battery",
            4: "fault",
        }.get(cast(int, (d.get("optionals") or {}).get("powerStatus"))),
    ),
    EzvizSensorEntityDescription(
        key="alarm_sound_mod",
        translation_key="alarm_sound_mod",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("alarm_sound_mod"),
    ),
    EzvizSensorEntityDescription(
        key="last_alarm_time",
        translation_key="last_alarm_time",
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.get("last_alarm_time"),
    ),
    EzvizSensorEntityDescription(
        key="Seconds_Last_Trigger",
        translation_key="seconds_last_trigger",
        entity_registry_enabled_default=False,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("Seconds_Last_Trigger"),
    ),
    EzvizSensorEntityDescription(
        key="supported_channels",
        translation_key="supported_channels",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("supported_channels"),
    ),
    EzvizSensorEntityDescription(
        key="local_ip",
        translation_key="local_ip",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("local_ip"),
    ),
    EzvizSensorEntityDescription(
        key="wan_ip",
        translation_key="wan_ip",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("wan_ip"),
    ),
    EzvizSensorEntityDescription(
        key="PIR_Status",
        translation_key="pir_status",
        value_fn=lambda d: d.get("PIR_Status"),
    ),
    EzvizSensorEntityDescription(
        key="last_alarm_type_code",
        translation_key="last_alarm_type_code",
        value_fn=lambda d: d.get("last_alarm_type_code"),
    ),
    EzvizSensorEntityDescription(
        key="last_alarm_type_name",
        translation_key="last_alarm_type_name",
        value_fn=lambda d: d.get("last_alarm_type_name"),
    ),
    EzvizSensorEntityDescription(
        key="last_offline_time",
        translation_key="last_offline_time",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.get("last_offline_time"),
    ),
)


@callback
def _async_remove_retired_image_url_sensors(
    hass: HomeAssistant, entry: EzvizConfigEntry
) -> None:
    """Retire only this account's URL sensors, including pre-migration IDs."""
    registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
        if (
            entity.platform == DOMAIN
            and entity.domain == "sensor"
            and (
                entity.unique_id.lower().endswith(".last_alarm_pic")
                or (
                    "." not in entity.unique_id
                    and entity.unique_id.lower().endswith("_last_alarm_pic")
                )
            )
        ):
            registry.async_remove(entity.entity_id)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: EzvizConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up EZVIZ sensors based on a config entry."""
    coordinator: EzvizDataUpdateCoordinator = entry.runtime_data.coordinator

    # Remove retired IDs before migration so legacy URL sensors do not generate
    # an unmapped-ID repair or survive as misleading unavailable entities.
    _async_remove_retired_image_url_sensors(hass, entry)

    await migrate_unique_ids_with_coordinator(
        hass,
        entry,
        coordinator,
        platform_domain="sensor",
        allowed_keys=tuple(desc.key for desc in (*SENSORS, *NETWORK_SENSORS)),
    )

    if (push := getattr(entry.runtime_data, "push", None)) is not None:
        # HA schedules the local read only while a metric has a listener. Never
        # wait for push startup (which follows platform setup) or poll devices.
        health: DataUpdateCoordinator[PushValues] = DataUpdateCoordinator(
            hass,
            _LOGGER,
            name="EZVIZ push diagnostics",
            config_entry=entry,
            update_interval=timedelta(seconds=15),
            update_method=partial(_async_push_values, push),
            always_update=False,
        )
        health.async_set_updated_data({})
        async_add_entities(
            EzvizPushSensor(health, entry.entry_id, desc) for desc in _PUSH_SENSORS
        )

    # A reload can fall between observations. Restore this entry's sensor IDs,
    # not their old readings, and still require evidence for first discovery.
    registered = frozenset(
        entity.unique_id
        for entity in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
        if entity.platform == DOMAIN and entity.domain == "sensor"
    )
    async_add_inventory_entities(
        coordinator,
        entry,
        async_add_entities,
        "detector",
        partial(detector_sensors, registered=registered),
    )
    async_add_inventory_entities(
        coordinator,
        entry,
        async_add_entities,
        None,
        partial(network_sensors, registered=registered),
    )

    async_add_entities(
        EzvizSensor(coordinator, serial, desc)
        for serial, camera_data in coordinator.data.items()
        for desc in SENSORS
        if desc.key != "sd_card_status" and _is_desc_supported(camera_data, desc)
    )

    sd_status = next(desc for desc in SENSORS if desc.key == "sd_card_status")

    def camera_sd_status(
        serial: str, data: dict[str, Any], existing: EzvizSensor | None
    ) -> EzvizSensor | None:
        if existing is None and _is_desc_supported(data, sd_status):
            return EzvizSensor(coordinator, serial, sd_status)
        return None

    async_add_camera_inventory_entities(
        coordinator, entry, async_add_entities, camera_sd_status
    )


class EzvizSensor(EzvizEntity, SensorEntity):
    """Set up EZVIZ sensors from coordinator data."""

    _attr_has_entity_name = True
    entity_description: EzvizSensorEntityDescription

    def __init__(
        self,
        coordinator: EzvizDataUpdateCoordinator,
        serial: str,
        description: EzvizSensorEntityDescription,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator, serial)
        self.entity_description = description
        self._attr_unique_id = f"{serial}_{description.key}"

    @property
    @override
    def available(self) -> bool:
        """Keep missing readings unknown unless the sensor is inapplicable."""
        available = self.entity_description.available_fn
        return super().available and (available is None or available(self.data))

    @property
    @override
    def native_value(self) -> StateType:
        """Return the sensor's value from the coordinator snapshot."""
        return self.entity_description.value_fn(self.data)


class EzvizOptionalNetworkSensor(EzvizSensor):
    """Do not enable new bulb, monitor or plug diagnostics automatically."""

    _attr_entity_registry_enabled_default = False


def network_sensors(
    coordinator: EzvizDataUpdateCoordinator,
    serial: str,
    state: DeviceState,
    *,
    registered: frozenset[str] = frozenset(),
) -> list[EzvizSensor]:
    """Discover valid telemetry later as well, without another network request."""
    if not coordinator.device_is_current(serial):
        return []
    entity_type = EzvizSensor if state.kind == "camera" else EzvizOptionalNetworkSensor
    data = coordinator.device_data(serial)
    return [
        entity_type(coordinator, serial, desc)
        for desc in NETWORK_SENSORS
        if f"{serial}_{desc.key}" in registered or desc.value_fn(data) is not None
    ]


DETECTOR_SENSORS = (
    SensorEntityDescription(
        key="battery_level",
        device_class=SensorDeviceClass.BATTERY,
        native_unit_of_measurement=PERCENTAGE,
    ),
    *(
        SensorEntityDescription(
            key=key,
            translation_key=key,
            entity_category=EntityCategory.DIAGNOSTIC,
            entity_registry_enabled_default=False,
        )
        for key in (
            "door_status",
            "water_leak_status",
            "siren_work_state",
            "zigbee_signal",
            "power_mode",
            "door_open_remind",
            "door_closed_remind",
            "door_open_gateway_alarm",
            "door_closed_gateway_alarm",
            "door_open_detection_time",
            "siren_alarm_volume",
            "siren_alarm_duration",
            "siren_tamper_detection",
            "siren_motion_detection",
        )
    ),
)


def _detector_value(state: DeviceState, key: str) -> StateType:
    """Keep usable raw scalars without guessing model-specific codes or units."""
    if state.capabilities.has(key) is not True:
        return None
    if key == "battery_level":
        return state.battery_level
    value = state.values.get(key)
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, str):
        return value if value.strip() and len(value) <= MAX_LENGTH_STATE_STATE else None
    return value if isinstance(value, (int, float)) else None


def detector_sensors(
    coordinator: EzvizDataUpdateCoordinator,
    serial: str,
    state: DeviceState,
    *,
    registered: frozenset[str] = frozenset(),
) -> list[EzvizDetectorSensor]:
    """Restore known sensors or discover a detector reading for the first time."""
    if not coordinator.device_is_current(serial):
        return []
    return [
        EzvizDetectorSensor(coordinator, serial, desc)
        for desc in DETECTOR_SENSORS
        if f"{serial}_{desc.key}" in registered
        or _detector_value(state, desc.key) is not None
    ]


class EzvizDetectorSensor(EzvizInventoryEntity, SensorEntity):
    """Diagnostics share inventory freshness and preserve zero/false/unknown."""

    def __init__(
        self,
        coordinator: EzvizDataUpdateCoordinator,
        serial: str,
        desc: SensorEntityDescription,
    ) -> None:
        """Initialize the owner and its cached dependencies."""
        super().__init__(coordinator, serial)
        self.entity_description = desc
        self._attr_unique_id = f"{serial}_{desc.key}"

    @property
    @override
    def native_value(self) -> StateType:
        """Return the cached reading without inventing enum semantics."""
        if (state := self.device_state) is None:
            return None
        return _detector_value(state, self.entity_description.key)
