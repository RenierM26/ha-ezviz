"""Optional EZVIZ settings and diagnostics through real SDK polls and HA registries."""

import asyncio
from collections.abc import AsyncIterator, Coroutine
from copy import deepcopy
from datetime import timedelta
import logging
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import urlsplit

import custom_components
from custom_components.ezviz_cloud import binary_sensor, sensor, switch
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

# Register the shared synthetic SDK poll fixture in this module.
producer = state_producer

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
    plug_type = registry.async_get_entity_id("sensor", DOMAIN, "PLUG01_network_type")
    assert (
        registry.async_get(plug_type).disabled_by
        is er.RegistryEntryDisabler.INTEGRATION
    )
    assert registry.async_get_entity_id("sensor", DOMAIN, "PLUG01_wifi_ssid") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, "PLUG01_wifi_signal") is None
    assert registry.async_get_entity_id("sensor", DOMAIN, "LIGHT1_wifi_signal") is None

    records["CAM001"]["WIFI"] = {"netType": "wire", "ssid": "Synthetic", "signal": 60}
    records["PLUG01"]["WIFI"] = {
        "netType": "wireless",
        "ssid": "Synthetic",
        "signal": 0,
    }
    records["LIGHT1"]["WIFI"] = {"netType": "wifi", "ssid": "Synthetic", "signal": "94"}
    await poll(hass, account)
    assert hass.states.get(camera_id).state == "unavailable"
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
        "SWITCH": [
            {"type": 600, "channelNo": 0, "enable": 1},
            *[{"type": 600, **row} for row in channel_rows],
        ],
    }
    state = PlugState("test", "plug", values, DeviceCapabilities(frozenset()))
    assert switch._outlet_recovery_state(state) is expected
