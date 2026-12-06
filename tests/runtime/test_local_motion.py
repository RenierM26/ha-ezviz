"""Automatic motion setup, destination ownership, and native event delivery."""

from ipaddress import IPv4Address
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from pyezvizapi.exceptions import PyEzvizError
from pyezvizapi.push.lan import LanAlarmEvent
import pytest

from custom_components.ezviz_cloud import (
    _async_apply_motion_destination,
    _async_prepare_motion,
    _async_start_motion,
    _watch_motion_addresses,
    event,
    local,
    local_motion,
    options_flow,
)
from custom_components.ezviz_cloud.const import CONF_ENC_KEY, CONF_RTSP_USES_VERIFICATION_CODE
from custom_components.ezviz_cloud.options_flow import EzvizOptionsFlowHandler
from custom_components.ezviz_cloud.runtime import RuntimeCleanup
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import AbortFlow, FlowResultType
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .test_local import flow_setup as shared_flow_setup  # noqa: F401 - options flow fixture


@pytest.fixture
def flow_runtime(hass, shared_flow_setup):  # noqa: F811
    entry, _, coordinator, _ = shared_flow_setup
    runtime = entry.runtime_data = RuntimeCleanup(hass, coordinator)
    runtime.motion_store = Store(hass, 1, f"ezviz_cloud.motion_writes.{entry.entry_id}")
    return shared_flow_setup


SERIAL = "A12345678"
OPTIONS = {
    "serial": SERIAL,
    "bind_host": "192.168.1.2",
    "camera_host": "192.168.1.3",
    "port": 7200,
    "previous_host": None,
    "previous_port": None,
}
TARGET = ("192.168.1.2", 7200)
OTHER = "A12345679"


@pytest.fixture(autouse=True)
def route_and_candidate(monkeypatch):
    route = Mock(return_value=TARGET[0])
    enabled = AsyncMock(return_value=[IPv4Address(TARGET[0])])
    monkeypatch.setattr(local_motion.network_util, "async_get_source_ip", route)
    monkeypatch.setattr(local_motion.network, "async_get_enabled_source_ips", enabled)
    monkeypatch.setattr(options_flow, "supports_guarded_alarm_destination", lambda: True)
    return route, enabled


@pytest.mark.parametrize("routed,enabled", [(None, [TARGET[0]]), (TARGET[0], ["192.168.1.8"])])
async def test_route_unavailable_or_disallowed_fails_closed(
    hass, route_and_candidate, routed, enabled
):
    route, adapters = route_and_candidate
    route.return_value = routed
    adapters.return_value = [IPv4Address(host) for host in enabled]
    with pytest.raises(ValueError, match="No enabled IPv4 route"):
        await local_motion.async_discover_motion(hass, SERIAL, OPTIONS["camera_host"])


@pytest.mark.parametrize(
    "patch",
    [
        {"serial": "bad"},
        {"bind_host": "0.0.0.0"},
        {"camera_host": "8.8.8.8"},
        {"camera_host": "192.168.1.2"},
        {"port": False},
        {"port": 0},
    ],
)
def test_invalid_endpoint_is_rejected(patch):
    with pytest.raises(ValueError):
        local_motion.LocalMotionConfig.from_options(OPTIONS | patch)


async def test_matching_upload_emits_event_without_a_hold_timer(hass, monkeypatch):
    listener = AsyncMock()
    factory = Mock(return_value=listener)
    monkeypatch.setattr(local_motion, "LanAlarmListener", factory)
    motion = local_motion.LocalMotion("test", local_motion.LocalMotionConfig.from_options(OPTIONS))
    entity = event.EzvizLocalMotionEvent(motion)
    entity.hass = hass
    entity.entity_id = "event.test_local_motion"
    entity.platform = SimpleNamespace(platform_name="ezviz_cloud", config_entry=None)
    emitted = Mock()

    @callback
    def write_state():
        """Skip actual platform state registration."""
        pass

    monkeypatch.setattr(entity, "_trigger_event", emitted)
    monkeypatch.setattr(entity, "async_write_ha_state", write_state)
    await entity.async_internal_added_to_hass()
    await entity.async_added_to_hass()
    other = local_motion.LocalMotion(
        "test",
        local_motion.LocalMotionConfig.from_options(
            OPTIONS | {"serial": OTHER, "camera_host": "192.168.1.4"}
        ),
    )
    receiver = local_motion.MotionReceiver(
        TARGET,
        [motion, other],
        lambda selected, received: async_dispatcher_send(hass, selected.signal, received),
    )
    await receiver.listener.start()
    motion.available = other.available = True
    assert entity.available
    assert entity.extra_state_attributes == {"delivery": "waiting"}
    kwargs = factory.call_args.kwargs
    assert kwargs["cameras"] == {"192.168.1.3": SERIAL, "192.168.1.4": OTHER}
    alarm = kwargs["on_event"]
    alarm(LanAlarmEvent("Z12345678", 1, "motion", 1))
    alarm(LanAlarmEvent(SERIAL, 2, "motion", 1))
    alarm(LanAlarmEvent(OTHER, 1, "motion", 1))
    assert other.received
    assert motion.signal != other.signal
    emitted.assert_not_called()
    alarm(LanAlarmEvent(SERIAL, 1, "motion", 1))
    alarm(LanAlarmEvent(SERIAL, 1, "motion", 3))
    assert emitted.call_count == 2
    assert entity.extra_state_attributes == {"delivery": "verified"}
    await receiver.async_stop()
    alarm(LanAlarmEvent(SERIAL, 1, "motion", 1))
    assert emitted.call_count == 2
    assert not entity.available
    listener.close.assert_awaited_once()
    await entity.async_remove()


async def test_occupied_port_leaves_receiver_unavailable(hass, monkeypatch, flow_runtime):
    entry, _, coordinator, _ = flow_runtime
    runtime = entry.runtime_data
    listener = AsyncMock()
    listener.start.side_effect = OSError()
    monkeypatch.setattr(local_motion, "LanAlarmListener", Mock(return_value=listener))
    camera = Mock()
    monkeypatch.setattr(coordinator, "local_device", camera)
    motion = local_motion.LocalMotion("test", local_motion.LocalMotionConfig.from_options(OPTIONS))
    runtime.local_motion[SERIAL] = motion
    try:
        await _async_start_motion(hass, runtime, {SERIAL: OPTIONS})
        assert not motion.available
        assert runtime.motion_writes == set()
        camera.assert_not_called()
    finally:
        await runtime.async_stop()


@pytest.mark.parametrize(
    "current, writes, refused",
    [
        ((None, None), True, False),
        (TARGET, False, False),
        (("192.168.1.9", 7200), False, True),
    ],
)
def test_destination_update_does_not_overwrite_a_new_owner(current, writes, refused):
    client = Mock()
    client.alarm_destination.side_effect = [
        SimpleNamespace(host_ipv4=host, port=port) for host, port in (current, TARGET)
    ]
    config = Mock()
    config.client.return_value = client
    if refused:
        with pytest.raises(PyEzvizError):
            local.replace_alarm_destination(config, SERIAL, (None, None), TARGET)
    else:
        local.replace_alarm_destination(config, SERIAL, (None, None), TARGET)
    if writes:
        client.set_alarm_destination.assert_called_once_with(
            *TARGET, confirm=True, expected_destination=(None, None)
        )
    else:
        client.set_alarm_destination.assert_not_called()


async def test_receiver_uses_latest_inventory_ip(hass, flow_runtime):
    entry, _, coordinator, _ = flow_runtime
    runtime = entry.runtime_data
    try:
        coordinator.data[SERIAL] = {"device_category": "BatteryCamera", "local_ip": "192.168.1.4"}
        await _async_prepare_motion(hass, entry, runtime, {SERIAL: OPTIONS})
        assert not runtime.local_motion
        coordinator.data[SERIAL]["device_category"] = "IPC"
        await _async_prepare_motion(hass, entry, runtime, {SERIAL: OPTIONS})
        assert runtime.local_motion[SERIAL].config.camera_host == "192.168.1.4"
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize("initial", [None, "192.168.1.3"])
def test_address_watcher_reloads_once_on_valid_inventory_change(initial):
    data = {"device_category": "IPC", "local_ip": initial or "0.0.0.0"}
    coordinator = SimpleNamespace(
        data={SERIAL: data}, shutting_down=False, async_add_listener=Mock()
    )
    runtime = SimpleNamespace(coordinator=coordinator)
    entry = SimpleNamespace(entry_id="test", async_on_unload=Mock())
    reload_entry = Mock()
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_schedule_reload=reload_entry))

    _watch_motion_addresses(hass, entry, runtime, {SERIAL: initial})
    entry.async_on_unload.assert_called_once_with(coordinator.async_add_listener.return_value)
    refresh = coordinator.async_add_listener.call_args.args[0]
    refresh()
    data["local_ip"] = "8.8.8.8"
    refresh()
    reload_entry.assert_not_called()
    data["local_ip"] = "192.168.1.4"
    refresh()
    refresh()
    reload_entry.assert_called_once_with(entry.entry_id)


@pytest.mark.parametrize(
    "prior, confirm",
    [
        ((None, None), None),
        (TARGET, None),
        (("192.168.1.8", 9999), False),
        (("192.168.1.8", 9999), True),
    ],
)
async def test_options_discover_and_confirm_only_if_needed(
    hass, flow_runtime, monkeypatch, prior, confirm
):
    entry, _, coordinator, _ = flow_runtime
    coordinator.data[SERIAL] = {
        "device_category": "IPC",
        "local_ip": "192.168.1.3",
        "name": "Test camera",
    }
    execute = AsyncMock(return_value=prior)
    monkeypatch.setattr(
        coordinator, "local_device", Mock(return_value=SimpleNamespace(async_execute=execute))
    )
    original = {"timeout": 35}
    hass.config_entries.async_update_entry(entry, options=original)
    manager = hass.config_entries.options
    try:
        menu = await manager.async_init(entry.entry_id)
        flow_id = menu["flow_id"]
        await manager.async_configure(flow_id, {"next_step_id": "local_motion"})
        result = await manager.async_configure(flow_id, {"serial": SERIAL, "enable": True})
        execute.assert_awaited_once_with(local.alarm_destination)
        if confirm is not None:
            assert result["step_id"] == "local_motion_confirm"
            assert entry.options == original
            result = await manager.async_configure(flow_id, {"replace_destination": confirm})
        if confirm is False:
            assert result["step_id"] == "local_motion"
            assert entry.options == original
            return
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options["local_motion"][SERIAL] == OPTIONS | {
            "previous_host": prior[0],
            "previous_port": prior[1],
            "write_tracking": True,
        }
        extra = OPTIONS | {"serial": OTHER}
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                "local_motion": {**entry.options["local_motion"], OTHER: extra},
            },
        )
        if prior != TARGET:
            await entry.runtime_data.async_record_motion_write(SERIAL, needed=True)
        coordinator.data.pop(SERIAL)  # A saved selection remains available while offline.

        menu = await manager.async_init(entry.entry_id)
        flow_id = menu["flow_id"]
        await manager.async_configure(flow_id, {"next_step_id": "local_motion"})
        result = await manager.async_configure(flow_id, {"serial": SERIAL, "enable": False})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        if prior != TARGET:
            execute.assert_awaited_with(local.replace_alarm_destination, TARGET, prior)
        else:
            execute.assert_awaited_once_with(local.alarm_destination)
        assert entry.options == original | {"local_motion": {OTHER: extra}}
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    "case,expected",
    [
        ("disabled", "local_motion_not_enabled"),
        ("switch", None),
        ("same", "local_motion_already_enabled"),
        ("failed", "local_motion_setup_failed"),
        ("removed", "local_motion_camera_unavailable"),
        ("shutdown", "integration_unavailable"),
        ("raced", "integration_unavailable"),
        ("confirm_stale", "integration_unavailable"),
        ("confirm_missing", "integration_unavailable"),
    ],
)
async def test_options_reject_invalid_or_stale_setup(
    hass, flow_runtime, monkeypatch, case, expected
):

    entry, _, coordinator, _ = flow_runtime
    coordinator.data[SERIAL] = {"device_category": "IPC", "local_ip": "192.168.1.3"}
    flow = EzvizOptionsFlowHandler(entry)
    flow.hass = hass
    flow.handler = "ezviz_cloud"
    flow.context = {"source": "user", "entry_id": entry.entry_id}
    flow.flow_id = "test"
    manager = hass.config_entries.options
    try:
        if case in {"switch", "same"}:
            saved = OPTIONS if case == "same" else OPTIONS | {"serial": "A12345679"}
            hass.config_entries.async_update_entry(entry, options={"local_motion": saved})
        if case == "confirm_missing":
            assert (await flow.async_step_local_motion_confirm())["reason"] == expected
            return
        menu = await manager.async_init(entry.entry_id)
        flow_id = menu["flow_id"]
        await manager.async_configure(flow_id, {"next_step_id": "local_motion"})

        async def read(*_args):
            if case == "failed":
                raise PyEzvizError("test")
            if case == "raced":
                hass.config_entries.async_update_entry(entry, options={"local_motion": OPTIONS})
            return (None, None) if case == "switch" else ("192.168.1.8", 9999)

        monkeypatch.setattr(
            coordinator, "local_device", Mock(return_value=SimpleNamespace(async_execute=read))
        )
        if case == "removed":
            coordinator.data.pop(SERIAL)
        if case == "shutdown":
            coordinator.begin_shutdown()
        result = await manager.async_configure(
            flow_id, {"serial": SERIAL, "enable": case != "disabled"}
        )
        if case == "confirm_stale":
            coordinator.data.pop(SERIAL)
            result = await manager.async_configure(flow_id, {"replace_destination": True})
        if expected is None:
            assert result["type"] is FlowResultType.CREATE_ENTRY
        elif result["type"] is FlowResultType.ABORT:
            assert result["reason"] == expected
        else:
            assert expected in result["errors"].values()
    finally:
        await coordinator.async_close()


async def test_offline_unapplied_selection_can_be_cleared(hass, flow_runtime, monkeypatch):
    entry, _, coordinator, _ = flow_runtime
    camera = Mock()
    monkeypatch.setattr(coordinator, "local_device", camera)
    selections = {SERIAL: OPTIONS | {"write_tracking": True}, OTHER: OPTIONS | {"serial": OTHER}}
    hass.config_entries.async_update_entry(entry, options={"local_motion": selections})
    manager = hass.config_entries.options
    try:
        start = await manager.async_init(entry.entry_id)
        await manager.async_configure(start["flow_id"], {"next_step_id": "local_motion"})
        result = await manager.async_configure(
            start["flow_id"], {"serial": SERIAL, "enable": False}
        )
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options["local_motion"] == {OTHER: selections[OTHER]}
        camera.assert_not_called()
    finally:
        await coordinator.async_close()


async def test_unknown_write_is_journaled_before_sdk_dispatch(hass, flow_runtime, monkeypatch):
    entry, _, coordinator, _ = flow_runtime
    runtime = entry.runtime_data

    async def execute(operation, *_args, **_kwargs):
        if operation is local.alarm_destination:
            return None, None
        assert operation is local.replace_alarm_destination
        assert await runtime.motion_store.async_load() == [SERIAL]
        raise TimeoutError

    monkeypatch.setattr(
        "custom_components.ezviz_cloud.supports_guarded_alarm_destination", lambda: True
    )
    monkeypatch.setattr(
        coordinator, "local_device", Mock(return_value=SimpleNamespace(async_execute=execute))
    )
    try:
        with pytest.raises(TimeoutError):
            await _async_apply_motion_destination(runtime, SERIAL, (None, None), TARGET)
        assert runtime.motion_writes == {SERIAL}
    finally:
        await coordinator.async_close()


async def test_selected_camera_cannot_disable_its_lan_control(hass, flow_runtime):
    entry, _, coordinator, _ = flow_runtime
    hass.config_entries.async_update_entry(entry, options={"local_motion": {SERIAL: OPTIONS}})
    flow = EzvizOptionsFlowHandler(entry)
    flow.hass = hass
    flow.handler = entry.entry_id
    flow._cam_serial = SERIAL
    resolved = {
        CONF_USERNAME: "admin",
        CONF_PASSWORD: "synthetic-test",
        CONF_ENC_KEY: "",
        CONF_RTSP_USES_VERIFICATION_CODE: False,
        local.CONF_LOCAL_CONTROL_AUTH: local.LocalControlAuth.DISABLED,
    }
    try:
        with pytest.raises(AbortFlow) as err:
            flow._validated_camera_options(resolved)
        assert err.value.reason == "disable_local_motion_before_lan_control"
        flow._cam_serial = OTHER
        assert flow._validated_camera_options(resolved)["local_motion"] == {SERIAL: OPTIONS}
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize(
    "case", ["stale_runtime", "journal_error", "sdk_old", "owner_lost", "legacy_match"]
)
async def test_options_motion_safety_edges(hass, flow_runtime, monkeypatch, case):
    entry, _, coordinator, _ = flow_runtime
    runtime = entry.runtime_data
    coordinator.data[SERIAL] = {"device_category": "IPC", "local_ip": OPTIONS["camera_host"]}
    flow = EzvizOptionsFlowHandler(entry)
    flow.hass = hass
    flow.flow_id = "test"
    flow.handler = entry.entry_id
    expected = "integration_unavailable"
    enable = True
    camera = Mock()
    monkeypatch.setattr(coordinator, "local_device", camera)

    async def read(*_args):
        if case == "owner_lost":
            coordinator.begin_shutdown()
        return None, None

    camera.return_value = SimpleNamespace(async_execute=read)
    if case == "stale_runtime":
        entry.runtime_data = RuntimeCleanup(hass, coordinator)
    elif case == "journal_error":
        runtime.motion_journal_failed = True
    elif case == "sdk_old":
        expected = "local_motion_sdk_upgrade"
        monkeypatch.setattr(options_flow, "supports_guarded_alarm_destination", lambda: False)
    elif case == "legacy_match":
        enable = False
        saved = OPTIONS | {"previous_host": TARGET[0], "previous_port": TARGET[1]}
        hass.config_entries.async_update_entry(entry, options={"local_motion": saved})

    try:
        result = await flow._async_change_motion(runtime, SERIAL, enable)
        if case == "legacy_match":
            assert result["type"] is FlowResultType.CREATE_ENTRY
            assert "local_motion" not in result["data"]
            camera.assert_not_called()
        else:
            assert result["reason"] == expected
    finally:
        await coordinator.async_close()
