"""Opt-in LAN alarm listener lifecycle and HA motion state."""

from unittest.mock import AsyncMock, Mock

from pyezvizapi.push.lan import LanAlarmEvent
import pytest

from custom_components.ezviz_cloud import _setup_local_motion, binary_sensor, local_motion
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .test_local import flow_setup  # noqa: F401 - options flow fixture

SERIAL = "A12345678"
MODEL = "CS-C3X"
OPTIONS = {"serial": SERIAL, "bind_host": "192.168.1.2", "camera_host": "192.168.1.3", "port": 7200}


@pytest.mark.parametrize(
    "patch",
    [
        {"serial": "bad"},
        {"bind_host": "0.0.0.0"},
        {"bind_host": "192.168.1.3"},
        {"camera_host": "camera.example"},
        {"camera_host": "8.8.8.8"},
        {"camera_host": "224.0.0.1"},
        {"port": False},
        {"port": 0},
        {"port": 65536},
    ],
)
def test_invalid_endpoint_is_rejected(patch):
    with pytest.raises(ValueError):
        local_motion.LocalMotionConfig.from_options(OPTIONS | patch)


async def test_motion_refreshes_hold_without_retriggering_and_stops(hass, monkeypatch):
    listener = AsyncMock()
    factory = Mock(return_value=listener)
    monkeypatch.setattr(local_motion, "LanAlarmListener", factory)
    motion = local_motion.LocalMotion("test", local_motion.LocalMotionConfig.from_options(OPTIONS))
    sensor = binary_sensor.EzvizLocalMotionSensor(motion)
    sensor.hass = hass
    sensor.entity_id = "binary_sensor.test_local_motion"
    states = []

    @callback
    def write_state():
        states.append((sensor.available, sensor.is_on))

    monkeypatch.setattr(sensor, "async_write_ha_state", write_state)
    # Capture only motion holds; leave HA's own loop scheduling intact.
    holds = []
    original = hass.loop.call_later

    def call_later(delay, target, *args, **kwargs):
        if delay != local_motion.MOTION_HOLD_SECONDS or target.__name__ != "clear_motion":
            return original(delay, target, *args, **kwargs)
        handle = Mock()
        holds.append((target, handle))
        return handle

    monkeypatch.setattr(hass.loop, "call_later", call_later)
    await sensor.async_added_to_hass()
    assert not sensor.available
    assert sensor.unique_id == f"{SERIAL}_local_motion"
    await motion.async_start(lambda: async_dispatcher_send(hass, motion.signal))
    assert states == [(True, False)]
    kwargs = factory.call_args.kwargs
    assert kwargs["cameras"] == {"192.168.1.3": SERIAL}
    assert kwargs["bind_host"] == "192.168.1.2"
    assert kwargs["port"] == 7200
    alarm = kwargs["on_event"]
    alarm(LanAlarmEvent("Z12345678", 1, "motion", 1))
    alarm(LanAlarmEvent(SERIAL, 2, "motion", 1))
    assert not holds
    alarm(LanAlarmEvent(SERIAL, 1, "motion", 1))
    alarm(LanAlarmEvent(SERIAL, 1, "motion", 3))
    holds[0][1].cancel.assert_called_once()
    assert states == [(True, False), (True, True)]
    holds[1][0]()
    assert states[-1] == (True, False)
    alarm(LanAlarmEvent(SERIAL, 1, "motion", 1))
    await motion.async_stop()
    holds[2][1].cancel.assert_called_once()
    listener.close.assert_awaited_once()
    assert not sensor.available
    assert not sensor.is_on
    alarm(LanAlarmEvent(SERIAL, 1, "motion", 1))
    holds[2][0]()
    assert len(holds) == 3
    assert len(states) == 4
    await sensor.async_remove()


async def test_bind_failure_does_not_make_local_motion_available(monkeypatch, caplog):
    listener = AsyncMock()
    listener.start.side_effect = OSError("private endpoint 192.168.1.2")
    monkeypatch.setattr(local_motion, "LanAlarmListener", Mock(return_value=listener))
    motion = local_motion.LocalMotion("test", local_motion.LocalMotionConfig.from_options(OPTIONS))
    notify = Mock()
    await motion.async_start(notify)
    assert not motion.available
    assert not motion.is_on
    notify.assert_not_called()
    assert "Cannot start EZVIZ local motion listener (OSError)" in caplog.text
    assert "192.168.1.2" not in caplog.text
    await motion.async_stop()
    listener.close.assert_awaited_once()


async def test_mains_camera_eligibility_does_not_depend_on_model(hass, flow_setup):  # noqa: F811
    entry, _, coordinator, _ = flow_setup
    runtime = entry.runtime_data
    runtime.local_motion = None
    try:
        coordinator.data[SERIAL] = {"device_sub_category": MODEL, "device_category": "BatteryCamera"}
        _setup_local_motion(entry, runtime, OPTIONS)
        assert runtime.local_motion is None
        coordinator.data[SERIAL]["device_category"] = "IPC"
        _setup_local_motion(entry, runtime, OPTIONS)
        assert runtime.local_motion.config.serial == SERIAL
    finally:
        await coordinator.async_close()


async def test_options_opt_in_and_disable_preserve_existing_options(hass, flow_setup):  # noqa: F811
    entry, _, coordinator, reload = flow_setup
    coordinator.data[SERIAL] = {"device_sub_category": MODEL, "device_category": "IPC", "name": "Test camera"}
    original = {"timeout": 35, "cameras": {"CAM001": {"future": 7}}}
    hass.config_entries.async_update_entry(entry, options=original)
    manager = hass.config_entries.options
    try:
        menu = await manager.async_init(entry.entry_id)
        assert "local_motion" in menu["menu_options"]
        flow_id = menu["flow_id"]
        await manager.async_configure(flow_id, {"next_step_id": "local_motion"})
        result = await manager.async_configure(flow_id, OPTIONS | {"bind_host": "0.0.0.0"})
        assert result["errors"] == {"base": "local_motion_invalid"}
        assert entry.options == original
        result = await manager.async_configure(flow_id, OPTIONS)
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == original | {"local_motion": OPTIONS}
        await hass.async_block_till_done()
        reload.assert_awaited_once_with(entry.entry_id)

        coordinator.data.pop(SERIAL)
        menu = await manager.async_init(entry.entry_id)
        assert "local_motion" in menu["menu_options"]
        flow_id = menu["flow_id"]
        await manager.async_configure(flow_id, {"next_step_id": "local_motion"})
        result = await manager.async_configure(flow_id, {"serial": "disabled", "port": 7200})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert entry.options == original
    finally:
        await coordinator.async_close()


async def test_options_revalidate_selection_against_live_inventory(hass, flow_setup):  # noqa: F811
    entry, _, coordinator, reload = flow_setup
    coordinator.data[SERIAL] = {"device_sub_category": MODEL, "device_category": "IPC", "name": "Test camera"}
    hass.config_entries.async_update_entry(entry, options={"local_motion": "invalid imported value"})
    manager = hass.config_entries.options
    try:
        menu = await manager.async_init(entry.entry_id)
        flow_id = menu["flow_id"]
        await manager.async_configure(flow_id, {"next_step_id": "local_motion"})
        coordinator.data.pop(SERIAL)
        result = await manager.async_configure(flow_id, OPTIONS)
        assert result["errors"] == {"serial": "local_motion_camera_unavailable"}
        assert entry.options["local_motion"] == "invalid imported value"
        reload.assert_not_awaited()
    finally:
        await coordinator.async_close()
