"""Optional EZVIZ settings and diagnostics through real SDK polls and HA registries."""

import asyncio
from collections.abc import AsyncIterator, Coroutine
from copy import deepcopy
from datetime import timedelta
import json
import logging
from threading import get_ident
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import urlsplit

import custom_components
from custom_components.ezviz_cloud import binary_sensor, mqtt, sensor, switch
from custom_components.ezviz_cloud.const import DOMAIN
from custom_components.ezviz_cloud.coordinator import EzvizDataUpdateCoordinator
from pyezvizapi.devices.snapshot import DeviceCapabilities, PlugState
from pyezvizapi.exceptions import PyEzvizError
import pytest
from requests import PreparedRequest, Response

from homeassistant import loader
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.switch.const import DATA_COMPONENT
from homeassistant.components.switch.services import async_setup_services
from homeassistant.const import (
    EVENT_HOMEASSISTANT_START,
    EntityCategory,
    EntityStateAttribute,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import EntityComponent
from homeassistant.helpers.entity_platform import EntityPlatform, EntityPlatformModule

from tests.runtime.core_policy.test_state_boundary import (
    Producer,
    Records,
    coordinator_for,
    producer as state_producer,
)
from tests.runtime.test_hardening import entry_for

# Register the shared synthetic SDK poll fixture in this module.
producer = state_producer

RECOVERY_ID = "PLUG01_outlet_power_recovery"
HUMAN_LIGHT_ID = "CAM001_DEVICE_HUMAN_RELATE_LIGHT"
HUMAN_LIGHT_OFF = {"type": 41, "channelNo": 1, "enable": 0}


@pytest.fixture
async def account(
    hass: HomeAssistant, producer: Producer
) -> AsyncIterator[EzvizDataUpdateCoordinator]:
    """Register actual HA metadata; no live client login or device actions."""
    loader.async_setup(hass)
    integration = loader.Integration.resolve_from_root(hass, custom_components, DOMAIN)
    assert integration is not None
    hass.data[loader.DATA_INTEGRATIONS][DOMAIN] = integration
    coordinator = coordinator_for(hass, producer[0])
    assert coordinator.config_entry is not None
    coordinator.config_entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    try:
        yield coordinator
    finally:
        await coordinator.async_close()


@pytest.fixture
async def platforms() -> AsyncIterator[list[EntityPlatform]]:
    """Clean up platform listeners and entities before closing the test."""
    installed = []
    yield installed
    for platform in installed:
        await platform.async_reset()


async def install(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    domain: str,
) -> EntityPlatform:
    """Run the named platform's real setup callback and entity registration."""
    component = {"binary_sensor": binary_sensor, "sensor": sensor, "switch": switch}[
        domain
    ]
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain=domain,
        platform_name=DOMAIN,
        platform=cast(EntityPlatformModule, component),
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platforms.append(platform)
    assert (entry := account.config_entry) is not None
    platform.config_entry = entry
    await platform.platform_data.async_load_translations()
    await component.async_setup_entry(
        hass, entry, platform._async_schedule_add_entities_for_entry
    )
    await hass.async_block_till_done()
    return platform


async def poll(hass: HomeAssistant, account: EzvizDataUpdateCoordinator) -> None:
    """Advance one real SDK observation and deliver HA coordinator callbacks."""
    await account.async_refresh()
    await hass.async_block_till_done()


def enable(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    domain: str,
    unique_id: str,
) -> str:
    """Seed an enabled registry row, as if the owner opted in before this setup."""
    return (
        er.async_get(hass)
        .async_get_or_create(
            domain, DOMAIN, unique_id, config_entry=account.config_entry
        )
        .entity_id
    )


async def test_connectivity_distinguishes_offline_from_stale_and_unknown(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Offline is not a failed poll, missing device, malformed status, or LAN probe."""
    api, records, calls = producer
    records["DET001"]["deviceInfos"]["status"] = True  # Not vendor code 1.
    records["MON001"] = deepcopy(records["CAM001"])
    records["MON001"]["deviceInfos"].update(
        deviceSerial="MON001", deviceCategory="DBScreen", status="2"
    )
    registry = er.async_get(hass)
    camera_id = enable(hass, account, "binary_sensor", "CAM001_connectivity")
    monitor_id = enable(hass, account, "binary_sensor", "MON001_connectivity")
    await poll(hass, account)
    platform = await install(hass, account, platforms, "binary_sensor")
    assert len(calls) == 1
    assert hass.states.get(camera_id).state == "on"
    assert hass.states.get(monitor_id).state == "off"
    for serial in ("PLUG01", "LIGHT1"):
        entity_id = registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"{serial}_connectivity"
        )
        assert (
            registry.async_get(entity_id).disabled_by
            is er.RegistryEntryDisabler.INTEGRATION
        )
    assert (
        registry.async_get_entity_id("binary_sensor", DOMAIN, "DET001_connectivity")
        is None
    )

    records["CAM001"]["deviceInfos"]["status"] = 2
    records["DET001"]["deviceInfos"]["status"] = "1"
    await poll(hass, account)
    assert hass.states.get(camera_id).state == "off"
    assert not account.device_state("CAM001").online
    assert registry.async_get_entity_id("binary_sensor", DOMAIN, "DET001_connectivity")

    records["CAM001"]["deviceInfos"]["status"] = 99
    await poll(hass, account)
    assert hass.states.get(camera_id).state == "unavailable"
    records["CAM001"]["deviceInfos"]["status"] = 2
    with monkeypatch.context() as patch:

        def fail(_categories: object) -> None:
            raise PyEzvizError("synthetic poll failure")

        patch.setattr(api, "get_device_records", fail)
        await poll(hass, account)
        assert hass.states.get(monitor_id).state == "unavailable"
        account.merge_mqtt_update("CAM001", {"ext": {"image": "synthetic"}})
        assert hass.states.get(camera_id).state == "unavailable"

    removed = records.pop("CAM001")
    await poll(hass, account)
    assert not account.device_is_current("CAM001")
    assert hass.states.get(camera_id).state == "unavailable"
    assert hass.states.get(monitor_id).state == "off"
    records["CAM001"] = removed
    await poll(hass, account)
    assert hass.states.get(camera_id).state == "off"
    assert (
        registry.async_get_entity_id("binary_sensor", DOMAIN, "CAM001_connectivity")
        == camera_id
    )
    account.begin_shutdown()
    assert not platform.entities[camera_id].available


async def test_network_metadata_is_discovered_late_without_cluttering_other_devices(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
) -> None:
    """Retain camera IDs/defaults; apply observed Wi-Fi diagnostics to bulbs/plugs."""
    _, records, calls = producer
    records["CAM001"]["WIFI"] = {
        "netType": "wireless",
        "ssid": "Synthetic",
        "signal": "0",
    }
    records["CAM002"] = deepcopy(records["CAM001"])
    records["CAM002"]["deviceInfos"]["deviceSerial"] = "CAM002"
    records["CAM002"]["WIFI"] = {}
    records["PLUG01"]["WIFI"] = {
        "netType": "wire",
        "ssid": "Old wireless",
        "signal": 92,
    }
    registry = er.async_get(hass)
    await poll(hass, account)
    await install(hass, account, platforms, "sensor")
    assert len(calls) == 1

    camera_id = registry.async_get_entity_id("sensor", DOMAIN, "CAM001_wifi_signal")
    assert hass.states.get(camera_id).state == "0"
    assert registry.async_get(camera_id).disabled_by is None
    assert registry.async_get_entity_id("sensor", DOMAIN, "CAM002_wifi_signal") is None
    plug_type = registry.async_get_entity_id("sensor", DOMAIN, "PLUG01_network_type")
    assert (
        registry.async_get(plug_type).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    assert registry.async_get_entity_id("sensor", DOMAIN, "PLUG01_wifi_ssid") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, "PLUG01_wifi_signal") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, "LIGHT1_wifi_signal") is None

    records["CAM002"]["WIFI"] = deepcopy(records["CAM001"]["WIFI"])
    records["CAM001"]["WIFI"] = {"netType": "wire", "ssid": "Synthetic", "signal": 60}
    records["PLUG01"]["WIFI"] = {
        "netType": "wireless",
        "ssid": "Synthetic",
        "signal": 0,
    }
    records["LIGHT1"]["WIFI"] = {"netType": "wifi", "ssid": "Synthetic", "signal": "94"}
    await poll(hass, account)
    assert hass.states.get(camera_id).state == "unavailable"
    late_id = registry.async_get_entity_id("sensor", DOMAIN, "CAM002_wifi_signal")
    assert registry.async_get(late_id).disabled_by is None
    assert hass.states.get(late_id).state == "0"
    assert len(calls) == 2
    for serial in ("PLUG01", "LIGHT1"):
        for key in ("wifi_ssid", "wifi_signal", "network_type"):
            entity_id = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{serial}_{key}"
            )
            assert (
                registry.async_get(entity_id).disabled_by
                is er.RegistryEntryDisabler.INTEGRATION
            )
    assert registry.async_get_entity_id("sensor", DOMAIN, "DET001_wifi_signal") is None

    records["CAM001"]["WIFI"] = {
        "netType": "wireless",
        "ssid": "Synthetic",
        "signal": 100,
    }
    await poll(hass, account)
    assert (
        registry.async_get_entity_id("sensor", DOMAIN, "CAM001_wifi_signal")
        == camera_id
    )
    assert hass.states.get(camera_id).state == "100"


@pytest.mark.parametrize(
    ("missing", "expected"),
    [
        ("netType", ("unknown", "Synthetic", "62")),
        ("ssid", ("wifi", "unknown", "unknown")),
        ("signal", ("wifi", "Synthetic", "unknown")),
    ],
)
async def test_camera_missing_wireless_telemetry_is_not_ethernet(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    missing: str,
    expected: tuple[str, str, str],
) -> None:
    """Missing data is unknown; only explicit Ethernet suppresses Wi-Fi entities."""
    _, records, _ = producer
    camera = records["CAM001"]
    wifi = {"netType": "wireless", "ssid": "Synthetic", "signal": 62}
    camera["WIFI"] = wifi
    await poll(hass, account)
    await install(hass, account, platforms, "sensor")
    registry = er.async_get(hass)
    ids = [
        registry.async_get_entity_id("sensor", DOMAIN, f"CAM001_{key}")
        for key in ("network_type", "wifi_ssid", "wifi_signal")
    ]

    def readings() -> tuple[str, ...]:
        return tuple(hass.states.get(entity_id).state for entity_id in ids)

    assert readings() == ("wifi", "Synthetic", "62")
    camera["WIFI"] = {key: value for key, value in wifi.items() if key != missing}
    await poll(hass, account)
    assert readings() == expected

    camera["WIFI"] = {**wifi, "netType": "wire"}
    await poll(hass, account)
    assert readings() == ("ethernet", "unavailable", "unavailable")
    camera["WIFI"] = wifi
    await poll(hass, account)
    assert readings() == ("wifi", "Synthetic", "62")


@pytest.mark.parametrize("signal", [None, True, -42, 101, 12.5, {"invalid": 20}])
async def test_malformed_wifi_signal_does_not_register_percent_sensor(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    producer: Producer,
    signal: object,
) -> None:
    """Do not convert booleans, fractional values, or guessed dBm into percent."""
    _, records, _ = producer
    records["LIGHT1"]["WIFI"] = {"ssid": "Synthetic", "signal": signal}
    await poll(hass, account)
    state = account.device_state("LIGHT1")
    assert state is not None
    assert [
        entity.unique_id for entity in sensor.network_sensors(account, "LIGHT1", state)
    ] == ["LIGHT1_wifi_ssid"]


async def test_detector_settings_only_expose_observed_read_only_codes(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
) -> None:
    """Optional raw readings don't invent units, on/off semantics or switches."""
    _, records, calls = producer
    records["DET001"]["FEATURE_INFO"] = {
        "0": {
            "global": {
                "DoorMagnetic": {
                    "OpenRemindSwitch": False,
                    "ClosedRemindSwitch": "0",
                    "OpenGateWaySwitch": 0,
                    "ClosedGateWaySwitch": 1,
                    "OpenDetectionTime": 0,
                }
            }
        }
    }
    records["SIREN1"] = deepcopy(records["DET001"])
    records["SIREN1"]["deviceInfos"]["deviceSerial"] = "SIREN1"
    records["SIREN1"]["FEATURE_INFO"] = {
        "0": {
            "global": {
                "SirenMgr": {
                    "SirenAlarmVolume": {"alarmVolume": 0},
                    "SirenAlarmDuration": {"alarmDuration": 60},
                    "SirenTamperCfg": {"tamperDetection": False},
                    "SirenMotionDetectCfg": {"moveDetection": {"unusable": 0}},
                }
            }
        }
    }
    reading_id = enable(hass, account, "sensor", "DET001_door_open_remind")
    await poll(hass, account)
    platform = await install(hass, account, platforms, "sensor")
    assert len(calls) == 1
    ent = platform.entities[reading_id]
    assert isinstance(ent, sensor.EzvizDetectorSensor)
    assert ent.native_value is False

    registry = er.async_get(hass)
    for serial, keys in (
        (
            "DET001",
            (
                "door_closed_remind",
                "door_open_gateway_alarm",
                "door_closed_gateway_alarm",
                "door_open_detection_time",
            ),
        ),
        (
            "SIREN1",
            ("siren_alarm_volume", "siren_alarm_duration", "siren_tamper_detection"),
        ),
    ):
        for key in keys:
            entity_id = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{serial}_{key}"
            )
            assert (
                registry.async_get(entity_id).disabled_by
                is er.RegistryEntryDisabler.INTEGRATION
            )
    assert (
        registry.async_get_entity_id("sensor", DOMAIN, "SIREN1_siren_motion_detection")
        is None
    )
    assert (
        registry.async_get_entity_id("sensor", DOMAIN, "DET001_siren_alarm_volume")
        is None
    )
    assert not sensor.detector_sensors(
        account, "CAM001", account.device_state("CAM001")
    )

    records["DET001"]["FEATURE_INFO"] = {}
    await poll(hass, account)
    assert hass.states.get(reading_id).state == "unknown"


async def test_registered_readings_survive_reload_without_current_values(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
) -> None:
    """Rebuild only this entry's observed sensors, never their previous values."""
    api, records, _ = producer
    entry = account.config_entry
    assert entry is not None
    registry = er.async_get(hass)
    reminder = enable(hass, account, "sensor", "DET001_door_open_remind")
    other = entry_for(hass)
    foreign = registry.async_get_or_create(
        "sensor", DOMAIN, "DET001_door_closed_remind", config_entry=other
    )
    door = {"0": {"global": {"DoorMagnetic": {"OpenRemindSwitch": False}}}}
    wifi = {"netType": "wireless", "ssid": "Synthetic", "signal": 0}
    records["DET001"]["FEATURE_INFO"] = door
    records["CAM001"]["WIFI"] = wifi
    await poll(hass, account)
    platform = await install(hass, account, platforms, "sensor")
    signal = registry.async_get_entity_id("sensor", DOMAIN, "CAM001_wifi_signal")
    assert hass.states.get(reminder).state == "False"
    assert hass.states.get(signal).state == "0"

    records["DET001"]["FEATURE_INFO"] = {}
    records["CAM001"]["WIFI"] = {}
    await poll(hass, account)
    assert hass.states.get(reminder).state == "unknown"
    await platform.async_reset()
    await entry._async_process_on_unload(hass)

    reloaded = EzvizDataUpdateCoordinator(
        hass, config_entry=entry, api=api, api_timeout=2
    )
    entry.runtime_data = SimpleNamespace(coordinator=reloaded)
    try:
        await poll(hass, reloaded)
        restored = await install(hass, reloaded, platforms, "sensor")
        assert hass.states.get(reminder).state == "unknown"
        assert hass.states.get(signal).state == "unknown"
        assert foreign.entity_id not in restored.entities
        assert registry.async_get(foreign.entity_id).config_entry_id == other.entry_id
        assert (
            registry.async_get_entity_id("sensor", DOMAIN, "DET001_siren_alarm_volume")
            is None
        )

        records["DET001"]["deviceInfos"]["status"] = 2
        records["CAM001"]["deviceInfos"]["status"] = 2
        await poll(hass, reloaded)
        assert hass.states.get(reminder).state == "unavailable"
        assert hass.states.get(signal).state == "unavailable"

        records["DET001"]["deviceInfos"]["status"] = 1
        records["CAM001"]["deviceInfos"]["status"] = 1
        records["DET001"]["FEATURE_INFO"] = door
        records["CAM001"]["WIFI"] = wifi
        await poll(hass, reloaded)
        assert hass.states.get(reminder).state == "False"
        assert hass.states.get(signal).state == "0"
    finally:
        await reloaded.async_close()


@pytest.mark.parametrize(
    ("mode", "rows", "shared"),
    [
        (None, [HUMAN_LIGHT_OFF], False),
        ("1", [HUMAN_LIGHT_OFF], False),
        ("2", [HUMAN_LIGHT_OFF], False),
        ("1,3", [HUMAN_LIGHT_OFF], False),
        (3.0, [HUMAN_LIGHT_OFF], False),
        (3, [{"type": 41, "enable": 0}], False),
        (3, [{"type": 41, "enable": 0, "channelNo": 0}], False),
        (3, [{"type": 41, "enable": 0, "channelNo": 2}], False),
        (3, [{**HUMAN_LIGHT_OFF, "enable": 2}], False),
        (3, [{**HUMAN_LIGHT_OFF, "enable": None}], False),
        (3, [HUMAN_LIGHT_OFF, {**HUMAN_LIGHT_OFF, "enable": 1}], False),
        (3, [{"type": 305, "channelNo": 1, "enable": 1}], False),
        (3, [HUMAN_LIGHT_OFF], True),
    ],
)
async def test_human_light_requires_exact_mode_and_known_matching_state(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    mode: object,
    rows: list[dict[str, object]],
    shared: bool,
) -> None:
    """No other mode, permission, sibling, absent or malformed value can opt in."""
    _, records, _ = producer
    records["CAM001"]["deviceInfos"]["supportExt"] = {"297": mode}
    records["CAM001"]["SWITCH"] = rows
    records["CAM001"]["resourceInfos"] = [{"shareType": 2 if shared else 1}]
    await poll(hass, account)
    await install(hass, account, platforms, "switch")
    assert (
        er.async_get(hass).async_get_entity_id("switch", DOMAIN, HUMAN_LIGHT_ID) is None
    )


def human_light_record(records: Records) -> dict[str, Any]:
    """A separate conflicting sibling should never drive the chosen app route."""
    record = records["CAM001"]
    record["deviceInfos"]["supportExt"] = {"297": "3"}
    record["SWITCH"] = [
        HUMAN_LIGHT_OFF,
        {**HUMAN_LIGHT_OFF, "channelNo": 2, "enable": 1},
    ]
    return record


async def test_human_light_can_be_discovered_late_and_is_disabled_by_default(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
) -> None:
    """Discover the capability only after a poll has observed both prerequisites."""
    _, records, calls = producer
    await poll(hass, account)
    await install(hass, account, platforms, "switch")
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("switch", DOMAIN, HUMAN_LIGHT_ID) is None
    human_light_record(records)
    await poll(hass, account)
    entity_id = registry.async_get_entity_id("switch", DOMAIN, HUMAN_LIGHT_ID)
    assert (
        registry.async_get(entity_id).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    assert hass.states.get(entity_id) is None
    assert len(calls) == 2


async def test_human_light_native_service_sends_only_proven_route(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise real SDK serialization, authoritative state and refused writes."""
    api, records, calls = producer
    camera = human_light_record(records)
    sent: list[PreparedRequest] = []
    allowed = True

    def send(request: PreparedRequest, **kwargs: object) -> Response:
        sent.append(request)
        response = Response()
        response.status_code = 200
        response._content = (
            b'{"meta":{"code":200}}' if allowed else b'{"meta":{"code":403}}'
        )
        return response

    monkeypatch.setattr(api._session, "send", send)
    hass.data[DATA_COMPONENT] = EntityComponent[SwitchEntity](
        logging.getLogger(__name__), "switch", hass
    )
    async_setup_services(hass)
    entity_id = enable(hass, account, "switch", HUMAN_LIGHT_ID)
    await poll(hass, account)
    platform = await install(hass, account, platforms, "switch")
    assert hass.states.get(entity_id).state == "off"
    ent = platform.entities[entity_id]
    assert ent.device_info.identifiers == {(DOMAIN, "CAM001")}
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": entity_id}, blocking=True
    )
    assert hass.states.get(entity_id).state == "off"  # ACK isn't a new observation.
    assert len(calls) == 1

    camera["SWITCH"] = [{**HUMAN_LIGHT_OFF, "enable": "1"}]
    await poll(hass, account)
    assert hass.states.get(entity_id).state == "on"
    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": entity_id}, blocking=True
    )
    allowed = False
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "switch", "turn_off", {"entity_id": entity_id}, blocking=True
        )
    assert [(req.method, urlsplit(req.url).path, req.body) for req in sent] == [
        ("PUT", f"/v3/devices/CAM001/1/{state}/41/switchStatus", None)
        for state in (1, 0, 0)
    ]

    camera["SWITCH"] = [{**HUMAN_LIGHT_OFF, "channelNo": 2, "enable": 0}]
    await poll(hass, account)
    assert hass.states.get(entity_id).state == "unavailable"
    with pytest.raises(HomeAssistantError, match="switch route is unavailable"):
        await ent.async_turn_on()
    assert len(sent) == 3


async def test_queued_human_light_write_rechecks_capability_after_poll(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A command waiting for an earlier write must not keep obsolete permissions."""
    api, records, _ = producer
    camera = human_light_record(records)
    entity_id = enable(hass, account, "switch", HUMAN_LIGHT_ID)
    await poll(hass, account)
    platform = await install(hass, account, platforms, "switch")
    ent = platform.entities[entity_id]
    queued = asyncio.Event()
    real_owned = account.async_execute_owned

    async def mark_queued(operation: Coroutine[Any, Any, None]) -> None:
        queued.set()
        await real_owned(operation)

    monkeypatch.setattr(account, "async_execute_owned", mark_queued)

    def unexpected_write(*args: object) -> None:
        pytest.fail(f"Stale gate dispatched a command: {args}")

    monkeypatch.setattr(api, "set_switch_v3", unexpected_write)
    async with account.settings._write_lock:
        task = asyncio.create_task(ent.async_turn_on())
        async with asyncio.timeout(2):
            await queued.wait()
            camera["deviceInfos"]["supportExt"] = {"297": "2"}
            await account.async_refresh()
    with pytest.raises(HomeAssistantError, match="switch route is unavailable"):
        await task
    assert hass.states.get(entity_id).state == "unavailable"


@pytest.mark.parametrize(
    ("channel_rows", "expected"),
    [
        ([], None),
        ([{"channelNo": 1, "enable": "0"}], False),
        ([{"channelNo": 1, "enable": None}], None),
        ([{"channelNo": 2, "enable": 1}], None),
        ([{"channelNo": 1, "enable": 0}, {"channelNo": 1, "enable": 1}], None),
    ],
)
def test_outlet_recovery_uses_only_explicit_channel_one(
    channel_rows: list[dict[str, Any]], expected: bool | None
) -> None:
    """Never substitute the relay or sibling-channel readback."""

    values = {
        "status": 1,
        "is_on": True,
        "supportExt": {"189": "1"},
        "resourceInfos": [{"deviceSerial": "test", "shareType": 1}],
        "SWITCH": [
            {"type": 600, "channelNo": 0, "enable": 1},
            *[{"type": 600, **row} for row in channel_rows],
        ],
    }
    state = PlugState("test", "plug", values, DeviceCapabilities(frozenset()))
    assert switch._outlet_recovery_state(state) is expected


@pytest.mark.parametrize(
    "invalid_owner", [True, False, 0.0, 1.0, "0_1", "-0", "01", "+1", " 1", "0 ", "１"]
)
async def test_outlet_recovery_discovery_requires_matching_ownership_and_opt_in(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    invalid_owner: object,
) -> None:
    """Only register recovery for a proven owner, without enabling it or changing power."""
    _, records, _ = producer
    plug = records["PLUG01"]
    plug["deviceInfos"]["supportExt"] = {"189": "1"}
    plug["SWITCH"] = [
        {"type": 14, "channelNo": 0, "enable": 1},
        {"type": 600, "channelNo": 1, "enable": 0},
    ]
    plug["resourceInfos"] = [{"deviceSerial": "OTHER", "shareType": 1}]
    await poll(hass, account)
    await install(hass, account, platforms, "switch")
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("switch", DOMAIN, RECOVERY_ID) is None

    plug["resourceInfos"] = [{"deviceSerial": "PLUG01", "shareType": invalid_owner}]
    await poll(hass, account)
    assert registry.async_get_entity_id("switch", DOMAIN, RECOVERY_ID) is None

    plug["resourceInfos"] = [{"deviceSerial": "PLUG01", "shareType": 1}]
    await poll(hass, account)
    entity_id = registry.async_get_entity_id("switch", DOMAIN, RECOVERY_ID)
    assert entity_id is not None
    assert (
        registry.async_get(entity_id).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    assert hass.states.get(entity_id) is None
    relay_id = registry.async_get_entity_id("switch", DOMAIN, "PLUG01_power")
    assert hass.states.get(relay_id).state == "on"


@pytest.mark.parametrize(
    ("owner", "revoked"),
    [("1", "2"), (0, "0_1"), ("0", "-0"), (1, True), ("1", "+1"), (1, " 0")],
)
async def test_outlet_recovery_requires_ownership_through_pagelist_and_write_lock(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    monkeypatch: pytest.MonkeyPatch,
    owner: int | str,
    revoked: object,
) -> None:
    """Shared or unproven ownership must never let a real SDK command through."""
    api, records, _ = producer
    monkeypatch.delattr(api, "get_device_records")
    plug = records["PLUG01"]["deviceInfos"]
    plug["supportExt"] = {"189": "1"}
    resource = {"deviceSerial": "PLUG01", "resourceId": "one", "shareType": 2}
    page = {
        "meta": {"code": 200},
        "page": {"hasNext": False},
        "deviceInfos": [plug],
        "resourceInfos": [resource],
        "SWITCH": {
            "PLUG01": [
                {"type": 14, "channelNo": 0, "enable": 1},
                {"type": 600, "channelNo": 0, "enable": 1},
                {"type": 600, "channelNo": 1, "enable": "0"},
            ]
        },
    }
    sent: list[tuple[str, str]] = []

    def request(method: str, path: str, **kwargs: object) -> dict:
        if (method, path) == ("GET", "/v3/userdevices/v1/resources/pagelist"):
            return deepcopy(page)
        sent.append((method, path))
        return {"meta": {"code": 200}}

    monkeypatch.setattr(api, "_request_json", request)
    await poll(hass, account)
    platform = await install(hass, account, platforms, "switch")
    registry = er.async_get(hass)
    assert registry.async_get_entity_id("switch", DOMAIN, RECOVERY_ID) is None
    relay_id = registry.async_get_entity_id("switch", DOMAIN, "PLUG01_power")
    assert hass.states.get(relay_id).state == "on"

    state = account.device_state("PLUG01")
    assert isinstance(state, PlugState)
    # SDK 3 must preserve ownership rows. Dropping them would otherwise make
    # every plug look ineligible and silently skip the permitted write below.
    assert state.as_dict()["resourceInfos"] == [resource]
    # A different resource's owned row must not override a shared row.
    page["resourceInfos"].append({**resource, "resourceId": "two", "shareType": 1})
    await poll(hass, account)
    assert registry.async_get_entity_id("switch", DOMAIN, RECOVERY_ID) is None

    page["resourceInfos"] = []
    await poll(hass, account)
    assert registry.async_get_entity_id("switch", DOMAIN, RECOVERY_ID) is None
    unproven = switch.EzvizOutletRecovery(account, "PLUG01")
    assert not unproven.available
    with pytest.raises(HomeAssistantError, match="recovery is unavailable"):
        await unproven.async_turn_on()
    assert not sent

    resource["shareType"] = owner
    page["resourceInfos"] = [resource]
    entity_id = enable(hass, account, "switch", RECOVERY_ID)
    await poll(hass, account)
    recovery = platform.entities[entity_id]
    assert hass.states.get(entity_id).state == "off"
    await recovery.async_turn_on()
    assert hass.states.get(entity_id).state == "off"  # No optimistic state.

    queued = asyncio.Event()
    real_owned = account.async_execute_owned

    async def mark_queued(operation: Coroutine[Any, Any, None]) -> None:
        queued.set()
        await real_owned(operation)

    monkeypatch.setattr(account, "async_execute_owned", mark_queued)
    async with account.settings._write_lock:
        pending = asyncio.create_task(recovery.async_turn_off())
        async with asyncio.timeout(2):
            await queued.wait()
            resource["shareType"] = revoked
            await account.async_refresh()
    with pytest.raises(HomeAssistantError, match="recovery is unavailable"):
        await pending
    assert hass.states.get(entity_id).state == "unavailable"
    assert hass.states.get(relay_id).state == "on"
    assert sent == [("PUT", "/v3/devices/PLUG01/1/1/600/switchStatus")]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        (("push_notify_alarm", "alarmEnable"), ("push_notify_call", "callingEnable")),
        (("push_notify_call", "callingEnable"), ("push_notify_alarm", "alarmEnable")),
    ],
)
async def test_push_switches_require_independent_observations_and_survive_reload(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    first: tuple[str, str],
    second: tuple[str, str],
) -> None:
    """After reload, only reclaim saved IDs when their settings return."""
    api, records, calls = producer
    entry = account.config_entry
    assert entry is not None
    camera = records["CAM001"]
    camera["deviceInfos"]["supportExt"] = {"7": "1", "101": "1"}
    camera["NODISTURB"] = {"enable": 1, "alarmEnable": 2, "callingEnable": "false"}
    registry = er.async_get(hass)

    def lookup(key: str) -> str | None:
        return registry.async_get_entity_id("switch", DOMAIN, f"CAM001_{key}")

    await poll(hass, account)
    platform = await install(hass, account, platforms, "switch")
    assert lookup(first[0]) is None
    assert lookup(second[0]) is None
    assert lookup("offline_notify") is None

    camera["deviceInfos"]["offlineNotify"] = "1"
    camera["NODISTURB"] = {first[1]: 0}
    await poll(hass, account)
    offline_id = lookup("offline_notify")
    assert offline_id is not None
    assert hass.states.get(offline_id).state == "on"
    first_id = lookup(first[0])
    assert first_id is not None
    assert hass.states.get(first_id).state == "on"
    assert lookup(second[0]) is None
    initial = platform.entities[first_id]

    camera["NODISTURB"] = {second[1]: "1"}
    await poll(hass, account)
    second_id = lookup(second[0])
    assert second_id is not None
    assert hass.states.get(second_id).state == "off"
    assert hass.states.get(first_id).state == "unavailable"
    assert EntityStateAttribute.RESTORED not in hass.states.get(first_id).attributes
    assert platform.entities[first_id] is initial
    assert len(calls) == 3

    await platform.async_reset()
    await entry._async_process_on_unload(hass)
    camera["NODISTURB"] = {"enable": 0}
    del camera["deviceInfos"]["offlineNotify"]
    camera["deviceInfos"]["supportExt"] = {}
    reloaded = EzvizDataUpdateCoordinator(
        hass, config_entry=entry, api=api, api_timeout=2
    )
    entry.runtime_data = SimpleNamespace(coordinator=reloaded)
    try:
        await poll(hass, reloaded)
        reloaded_platform = await install(hass, reloaded, platforms, "switch")
        for key, entity_id in (
            (first[0], first_id),
            (second[0], second_id),
            ("offline_notify", offline_id),
        ):
            assert lookup(key) == entity_id
            assert entity_id not in reloaded_platform.entities
            state = hass.states.get(entity_id)
            assert state.state == "unavailable"
            assert state.attributes[EntityStateAttribute.RESTORED] is True

        camera["deviceInfos"]["supportExt"] = {"101": 1}
        camera["NODISTURB"] = {first[1]: 1, second[1]: 0}
        camera["deviceInfos"]["offlineNotify"] = "0"
        await poll(hass, reloaded)
        assert {first_id, second_id, offline_id} <= reloaded_platform.entities.keys()
        assert hass.states.get(offline_id).state == "off"
        assert hass.states.get(first_id).state == "off"
        assert hass.states.get(second_id).state == "on"
        assert len(calls) == 5
    finally:
        await reloaded.async_close()


@pytest.mark.parametrize(
    "key", ["push_notify_alarm", "push_notify_call", "offline_notify"]
)
async def test_unsupported_saved_push_switch_can_be_removed(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    key: str,
) -> None:
    """Leave HA's removable placeholder alone until the camera qualifies."""
    _, records, _ = producer
    camera = records["CAM001"]
    # The alarm setting is missing and the call setting lacks doorbell talk.
    camera["NODISTURB"] = {"callingEnable": 0}
    camera["deviceInfos"]["supportExt"] = {"7": "1"}
    registry = er.async_get(hass)
    unique_id = f"CAM001_{key}"
    entity_id = enable(hass, account, "switch", unique_id)

    await poll(hass, account)
    platform = await install(hass, account, platforms, "switch")
    hass.bus.async_fire(EVENT_HOMEASSISTANT_START)
    await hass.async_block_till_done()
    assert entity_id not in platform.entities
    state = hass.states.get(entity_id)
    assert state.state == "unavailable"
    assert state.attributes[EntityStateAttribute.RESTORED] is True

    registry.async_remove(entity_id)
    await hass.async_block_till_done()
    await poll(hass, account)
    assert hass.states.get(entity_id) is None
    assert registry.async_get_entity_id("switch", DOMAIN, unique_id) is None

    camera["deviceInfos"]["supportExt"] = {"101": "1"}
    camera["NODISTURB"]["alarmEnable"] = 0
    camera["deviceInfos"]["offlineNotify"] = "1"
    await poll(hass, account)
    discovered = registry.async_get_entity_id("switch", DOMAIN, unique_id)
    assert discovered in platform.entities
    assert hass.states.get(discovered).state == "on"


@pytest.mark.parametrize(
    "support",
    [
        {},
        {"7": "1"},
        {"191": "1"},
        {"7": "1", "101": "0"},
        {"101": 0},
        {"101": -1},
        {"101": True},
        {"101": "1,0"},
        {"101": "bad"},
    ],
)
async def test_call_push_needs_doorbell_talk_not_alarm_voice(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    support: dict[str, object],
) -> None:
    """Raw call defaults alone cannot establish support for the call control."""
    _, records, _ = producer
    camera = records["CAM001"]
    camera["deviceInfos"]["supportExt"] = support
    camera["NODISTURB"] = {"alarmEnable": 0, "callingEnable": 0}
    await poll(hass, account)
    await install(hass, account, platforms, "switch")
    registry = er.async_get(hass)
    alarm = registry.async_get_entity_id("switch", DOMAIN, "CAM001_push_notify_alarm")
    assert hass.states.get(alarm).state == "on"
    assert (
        registry.async_get_entity_id("switch", DOMAIN, "CAM001_push_notify_call")
        is None
    )

    camera["deviceInfos"]["supportExt"] = {"101": "1"}
    await poll(hass, account)
    call = registry.async_get_entity_id("switch", DOMAIN, "CAM001_push_notify_call")
    assert hass.states.get(call).state == "on"
    camera["deviceInfos"]["supportExt"] = support
    await poll(hass, account)
    assert hass.states.get(call).state == "unavailable"
    assert hass.states.get(alarm).state == "on"


async def test_push_switches_skip_shared_cameras_and_foreign_registry_rows(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
) -> None:
    """Do not adopt another entry's IDs or create controls for a shared device."""
    _, records, _ = producer
    camera = records["CAM001"]
    camera["deviceInfos"]["offlineNotify"] = "1"
    camera["deviceInfos"]["supportExt"] = {"101": 1}
    camera["resourceInfos"] = [{"deviceSerial": "CAM001", "shareType": 2}]
    camera["NODISTURB"] = {"alarmEnable": 1, "callingEnable": 0}
    records["CAM002"] = deepcopy(camera)
    records["CAM002"]["deviceInfos"]["deviceSerial"] = "CAM002"
    records["CAM002"]["NODISTURB"] = {}
    records["CAM002"]["resourceInfos"] = []
    registry = er.async_get(hass)
    other = entry_for(hass)
    foreign = registry.async_get_or_create(
        "switch", DOMAIN, "CAM002_push_notify_alarm", config_entry=other
    )
    foreign_offline = registry.async_get_or_create(
        "switch", DOMAIN, "CAM002_offline_notify", config_entry=other
    )
    await poll(hass, account)
    platform = await install(hass, account, platforms, "switch")
    assert foreign_offline.entity_id not in platform.entities
    assert (
        registry.async_get(foreign_offline.entity_id).config_entry_id == other.entry_id
    )
    assert foreign.entity_id not in platform.entities
    assert registry.async_get(foreign.entity_id).config_entry_id == other.entry_id
    for key in ("push_notify_alarm", "push_notify_call", "offline_notify"):
        assert registry.async_get_entity_id("switch", DOMAIN, f"CAM001_{key}") is None

    camera["resourceInfos"] = [{"deviceSerial": "CAM001", "shareType": 1}]
    records["CAM002"]["NODISTURB"] = {"alarmEnable": 0}
    await poll(hass, account)
    assert foreign_offline.entity_id not in platform.entities
    assert (
        registry.async_get(foreign_offline.entity_id).config_entry_id == other.entry_id
    )
    assert foreign.entity_id not in platform.entities
    assert registry.async_get(foreign.entity_id).config_entry_id == other.entry_id
    alarm = registry.async_get_entity_id("switch", DOMAIN, "CAM001_push_notify_alarm")
    call = registry.async_get_entity_id("switch", DOMAIN, "CAM001_push_notify_call")
    offline = registry.async_get_entity_id("switch", DOMAIN, "CAM001_offline_notify")
    assert hass.states.get(offline).state == "on"
    assert hass.states.get(alarm).state == "off"
    assert hass.states.get(call).state == "on"
    camera["resourceInfos"][0]["shareType"] = "2"
    await poll(hass, account)
    assert hass.states.get(alarm).state == "unavailable"
    assert hass.states.get(call).state == "unavailable"
    assert hass.states.get(offline).state == "unavailable"


@pytest.mark.parametrize(
    ("category", "supported"),
    [("IPC", True), ("BDoorBell", True), ("VideocallCamera", False)],
)
def test_call_push_category_gate(category: str, supported: bool) -> None:
    """Check the app exclusion even for categories the SDK does not yet render."""
    data = {"supportExt": {"101": "1"}, "device_category": category}
    assert switch._supports_call_push(data) is supported


@pytest.mark.parametrize(
    ("key", "section", "raw_key", "inverted", "route", "form_key"),
    [
        (
            "push_notify_alarm",
            "NODISTURB",
            "alarmEnable",
            True,
            ("PUT", "/v3/alarms/CAM001/1/nodisturb"),
            "enable",
        ),
        (
            "push_notify_call",
            "NODISTURB",
            "callingEnable",
            True,
            ("PUT", "/v3/calling/CAM001/nodisturb"),
            "switchStatus",
        ),
        (
            "offline_notify",
            "deviceInfos",
            "offlineNotify",
            False,
            ("POST", "/api/device/notify/switch"),
            "status",
        ),
    ],
)
async def test_legacy_notifications_require_valid_raw_observation_and_recheck_writes(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    monkeypatch: pytest.MonkeyPatch,
    key: str,
    section: str,
    raw_key: str,
    inverted: bool,
    route: tuple[str, str],
    form_key: str,
) -> None:
    """Keep the legacy IDs/routes but never trust SDK compatibility booleans."""
    api, records, _ = producer
    camera = records["CAM001"]
    camera["deviceInfos"]["supportExt"] = {"101": "1"}
    camera["NODISTURB"] = {"enable": 0}
    entity_id = enable(hass, account, "switch", f"CAM001_{key}")
    sent: list[tuple[str, str, object]] = []

    def request(
        method: str, path: str, *, data: dict[str, object], **kwargs: object
    ) -> dict:
        sent.append((method, path, data[form_key]))
        return {"meta": {"code": 200}, "resultCode": 0}

    monkeypatch.setattr(api, "_request_json", request)
    await poll(hass, account)
    platform = await install(hass, account, platforms, "switch")
    # A saved ID alone must not provide a switch, even on a later invalid poll.
    assert entity_id not in platform.entities
    camera[section][raw_key] = "false"
    await poll(hass, account)
    assert entity_id not in platform.entities
    camera[section][raw_key] = 0
    await poll(hass, account)
    assert hass.states.get(entity_id).state == ("on" if inverted else "off")
    del camera[section][raw_key]
    await poll(hass, account)
    ent = platform.entities[entity_id]
    assert (
        er.async_get(hass).async_get(entity_id).entity_category is EntityCategory.CONFIG
    )
    assert hass.states.get(entity_id).state == "unavailable"  # No raw key.
    for invalid in (None, 2, "false", 0.0, [0]):
        camera[section][raw_key] = invalid
        await poll(hass, account)
        assert ent.is_on is None
        assert hass.states.get(entity_id).state == "unavailable"
    with pytest.raises(HomeAssistantError, match="setting is unavailable"):
        await ent.async_turn_on()
    with pytest.raises(HomeAssistantError, match="setting is unavailable"):
        await ent.async_turn_off()
    assert not sent

    for raw, flag in (("0", False), (True, True), (0, False), ("1", True)):
        camera[section][raw_key] = raw
        await poll(hass, account)
        assert hass.states.get(entity_id).state == ("on" if flag != inverted else "off")

    await ent.async_turn_on()
    await ent.async_turn_off()
    assert sent == [(*route, int(not inverted)), (*route, int(inverted))]
    assert hass.states.get(entity_id).state == ("off" if inverted else "on")

    queued = asyncio.Event()
    real_owned = account.async_execute_owned

    async def mark_queued(operation: Coroutine[Any, Any, None]) -> None:
        queued.set()
        await real_owned(operation)

    monkeypatch.setattr(account, "async_execute_owned", mark_queued)
    async with account.settings._write_lock:
        pending = asyncio.create_task(ent.async_turn_on())
        async with asyncio.timeout(2):
            await queued.wait()
            del camera[section][raw_key]
            await account.async_refresh()
    with pytest.raises(HomeAssistantError, match="setting is unavailable"):
        await pending
    assert len(sent) == 2
    assert hass.states.get(entity_id).state == "unavailable"

    if key == "push_notify_call":
        camera[section][raw_key] = 0
        await poll(hass, account)
        assert hass.states.get(entity_id).state == "on"
        queued.clear()
        async with account.settings._write_lock:
            pending = asyncio.create_task(ent.async_turn_off())
            async with asyncio.timeout(2):
                await queued.wait()
                camera["deviceInfos"]["supportExt"] = {"7": "1", "101": "0"}
                await account.async_refresh()
        with pytest.raises(HomeAssistantError, match="setting is unavailable"):
            await pending
        assert len(sent) == 2
        assert hass.states.get(entity_id).state == "unavailable"


PUSH_METRICS = (
    "push_connection",
    "push_last_notification",
    "push_received",
    "push_decoded",
    "push_decode_errors",
    "push_callback_errors",
    "push_reconnect_attempts",
)


@pytest.mark.parametrize("enabled", [False, True])
async def test_push_metrics_are_opt_in_account_scoped_and_private(
    hass: HomeAssistant,
    account: EzvizDataUpdateCoordinator,
    platforms: list[EntityPlatform],
    producer: Producer,
    enabled: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One worker sample for all enabled metrics; no poll or network dependency."""
    api, _, calls = producer
    entry = account.config_entry
    assert entry is not None
    await poll(hass, account)
    handler = mqtt.EzvizMqttHandler(hass, api, entry.entry_id)
    handler._coordinator = account
    entry.runtime_data.push = handler
    samples: list[int] = []
    snapshot: dict[str, Any] = {
        "state": "connected",
        "attempts": 3,
        "session": {"secret": "PRIVATE_SESSION"},
        "delivery": {
            "received": 16,
            "decoded": 10,
            "decode_errors": 2,
            "callback_errors": 1,
            "unknown": "PRIVATE_TOPIC",
        },
    }

    def diagnostics(*, include_delivery: bool) -> dict[str, Any]:
        assert include_delivery is True
        samples.append(get_ident())
        if not snapshot:
            raise OSError("PRIVATE_FAILURE")
        return snapshot

    handler._mqtt = SimpleNamespace(get_push_diagnostics=diagnostics)
    registry = er.async_get(hass)
    if enabled:
        for key in PUSH_METRICS:
            enable(hass, account, "sensor", f"{entry.entry_id}_{key}")
    platform = await install(hass, account, platforms, "sensor")
    ids = {}
    for key in PUSH_METRICS:
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_{key}"
        )
        assert entity_id is not None
        ids[key] = entity_id
        row = registry.async_get(entity_id)
        assert row.config_entry_id == entry.entry_id
        assert row.device_id is None
        assert row.entity_category is EntityCategory.DIAGNOSTIC
        assert row.disabled is not enabled
        assert (entity_id in platform.entities) is enabled
    assert not samples
    if not enabled:
        return

    metrics = platform.entities[ids["push_connection"]].coordinator
    assert metrics is not account
    assert metrics._unsub_refresh is not None
    account.last_update_success = False
    await metrics.async_refresh()
    assert len(samples) == 1 and samples[0] != get_ident()
    assert len(calls) == 1
    assert [hass.states.get(ids[key]).state for key in PUSH_METRICS] == [
        "connected",
        "unknown",
        "16",
        "10",
        "2",
        "1",
        "2",
    ]
    report = await hass.async_add_executor_job(handler.get_diagnostics)
    assert "PRIVATE_" not in json.dumps(report)
    assert not account.last_update_success

    await hass.async_add_executor_job(
        handler._on_message, {"ext": {"device_serial": "CAM001", "channel_type": 1}}
    )
    await hass.async_block_till_done()
    snapshot.update(
        state="retry_wait",
        attempts=1,
        delivery={"decoded": True, "received": -1, "callback_errors": "PRIVATE_VALUE"},
    )
    await metrics.async_refresh()
    assert hass.states.get(ids["push_connection"]).state == "retry_wait"
    assert hass.states.get(ids["push_reconnect_attempts"]).state == "0"
    assert hass.states.get(ids["push_last_notification"]).state != "unknown"
    for key in (
        "push_decoded",
        "push_received",
        "push_callback_errors",
        "push_decode_errors",
    ):
        assert hass.states.get(ids[key]).state == "unknown"
    assert "PRIVATE_" not in json.dumps(
        await hass.async_add_executor_job(handler.get_diagnostics)
    )

    snapshot.clear()
    await metrics.async_refresh()
    assert hass.states.get(ids["push_connection"]).state == "unavailable"
    assert "PRIVATE_" not in caplog.text
    snapshot.update(state="connected", attempts=2, delivery={"decoded": 11})
    await metrics.async_refresh()
    assert hass.states.get(ids["push_connection"]).state == "connected"
    assert hass.states.get(ids["push_decoded"]).state == "11"
    assert len(calls) == 1
    await platform.async_reset()
    assert metrics._unsub_refresh is None
