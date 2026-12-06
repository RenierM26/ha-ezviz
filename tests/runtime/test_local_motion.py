"""Automatic motion setup, destination ownership, and native event delivery."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from pyezvizapi.exceptions import PyEzvizError
from pyezvizapi.push.lan import LanAlarmEvent
import pytest

from custom_components.ezviz_cloud import (
    _setup_local_motion,
    _watch_motion_address,
    event,
    local,
    local_motion,
)
from custom_components.ezviz_cloud.options_flow import EzvizOptionsFlowHandler
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .test_local import flow_setup  # noqa: F401 - options flow fixture

SERIAL = "A12345678"
OPTIONS = {
    "serial": SERIAL, "bind_host": "192.168.1.2", "camera_host": "192.168.1.3",
    "port": 7200, "previous_host": None, "previous_port": None,
}
TARGET = ("192.168.1.2", 7200)


@pytest.mark.parametrize("patch", [
    {"serial": "bad"}, {"bind_host": "0.0.0.0"}, {"camera_host": "8.8.8.8"},
    {"camera_host": "192.168.1.2"}, {"port": False}, {"port": 0},
])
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
    await motion.async_start(lambda received: async_dispatcher_send(hass, motion.signal, received))
    assert entity.available
    assert entity.extra_state_attributes == {"delivery": "waiting"}
    kwargs = factory.call_args.kwargs
    assert kwargs["cameras"] == {"192.168.1.3": SERIAL}
    alarm = kwargs["on_event"]
    alarm(LanAlarmEvent("Z12345678", 1, "motion", 1))
    alarm(LanAlarmEvent(SERIAL, 2, "motion", 1))
    emitted.assert_not_called()
    alarm(LanAlarmEvent(SERIAL, 1, "motion", 1))
    alarm(LanAlarmEvent(SERIAL, 1, "motion", 3))
    assert emitted.call_count == 2
    assert entity.extra_state_attributes == {"delivery": "verified"}
    await motion.async_stop()
    alarm(LanAlarmEvent(SERIAL, 1, "motion", 1))
    assert emitted.call_count == 2
    assert not entity.available
    listener.close.assert_awaited_once()
    await entity.async_remove()


async def test_occupied_port_leaves_receiver_unavailable(monkeypatch):
    listener = AsyncMock()
    listener.start.side_effect = OSError()
    monkeypatch.setattr(local_motion, "LanAlarmListener", Mock(return_value=listener))
    motion = local_motion.LocalMotion("test", local_motion.LocalMotionConfig.from_options(OPTIONS))
    await motion.async_start(Mock())
    assert not motion.available
    await motion.async_stop()


@pytest.mark.parametrize("current, writes, refused", [
    ((None, None), True, False),
    (TARGET, False, False),
    (("192.168.1.9", 7200), False, True),
])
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
        client.set_alarm_destination.assert_called_once_with(*TARGET, confirm=True)
    else:
        client.set_alarm_destination.assert_not_called()


async def test_receiver_uses_latest_inventory_ip(hass, flow_setup):  # noqa: F811
    entry, _, coordinator, _ = flow_setup
    runtime = entry.runtime_data
    runtime.local_motion = None
    try:
        coordinator.data[SERIAL] = {"device_category": "BatteryCamera", "local_ip": "192.168.1.4"}
        _setup_local_motion(entry, runtime, OPTIONS)
        assert runtime.local_motion is None
        coordinator.data[SERIAL]["device_category"] = "IPC"
        _setup_local_motion(entry, runtime, OPTIONS)
        assert runtime.local_motion.config.camera_host == "192.168.1.4"
    finally:
        await coordinator.async_close()


def test_address_watcher_reloads_once_on_valid_inventory_change():
    config = local_motion.LocalMotionConfig.from_options(OPTIONS)
    motion = local_motion.LocalMotion("test", config)
    data = {"device_category": "IPC", "local_ip": config.camera_host}
    coordinator = SimpleNamespace(
        data={SERIAL: data}, shutting_down=False, async_add_listener=Mock()
    )
    runtime = SimpleNamespace(coordinator=coordinator)
    entry = SimpleNamespace(entry_id="test", async_on_unload=Mock())
    reload_entry = Mock()
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_schedule_reload=reload_entry))

    _watch_motion_address(hass, entry, runtime, motion)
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


@pytest.mark.parametrize("prior, confirm", [
    ((None, None), None),
    (TARGET, None),
    (("192.168.1.8", 9999), False),
    (("192.168.1.8", 9999), True),
])
async def test_options_discover_and_confirm_only_if_needed(hass, flow_setup, monkeypatch, prior, confirm):  # noqa: F811
    entry, _, coordinator, _ = flow_setup
    coordinator.data[SERIAL] = {"device_category": "IPC", "local_ip": "192.168.1.3", "name": "Test camera"}
    monkeypatch.setattr(local_motion.network, "async_get_source_ip", AsyncMock(return_value=TARGET[0]))
    execute = AsyncMock(return_value=prior)
    monkeypatch.setattr(coordinator, "local_device", Mock(return_value=SimpleNamespace(async_execute=execute)))
    original = {"timeout": 35}
    hass.config_entries.async_update_entry(entry, options=original)
    manager = hass.config_entries.options
    try:
        menu = await manager.async_init(entry.entry_id)
        flow_id = menu["flow_id"]
        await manager.async_configure(flow_id, {"next_step_id": "local_motion"})
        result = await manager.async_configure(flow_id, {"serial": SERIAL})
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
        assert entry.options["local_motion"] == OPTIONS | {"previous_host": prior[0], "previous_port": prior[1]}

        menu = await manager.async_init(entry.entry_id)
        flow_id = menu["flow_id"]
        await manager.async_configure(flow_id, {"next_step_id": "local_motion"})
        result = await manager.async_configure(flow_id, {"serial": "disabled"})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        execute.assert_awaited_with(local.replace_alarm_destination, TARGET, prior)
        assert entry.options == original
    finally:
        await coordinator.async_close()


@pytest.mark.parametrize("case,expected", [
    ("disabled", None), ("switch", "local_motion_disable_first"),
    ("same", "local_motion_already_enabled"), ("failed", "local_motion_setup_failed"),
    ("removed", "local_motion_camera_unavailable"), ("shutdown", "integration_unavailable"),
    ("raced", "integration_unavailable"), ("confirm_stale", "integration_unavailable"),
    ("confirm_missing", "integration_unavailable"),
])
async def test_options_reject_invalid_or_stale_setup(hass, flow_setup, monkeypatch, case, expected):  # noqa: F811

    entry, _, coordinator, _ = flow_setup
    coordinator.data[SERIAL] = {"device_category": "IPC", "local_ip": "192.168.1.3"}
    monkeypatch.setattr(local_motion.network, "async_get_source_ip", AsyncMock(return_value=TARGET[0]))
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
            return "192.168.1.8", 9999

        monkeypatch.setattr(coordinator, "local_device", Mock(return_value=SimpleNamespace(async_execute=read)))
        if case == "removed":
            coordinator.data.pop(SERIAL)
        if case == "shutdown":
            coordinator.begin_shutdown()
        result = await manager.async_configure(flow_id, {"serial": "disabled" if case == "disabled" else SERIAL})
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
