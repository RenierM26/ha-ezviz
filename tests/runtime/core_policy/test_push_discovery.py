"""Account-local Channel-99 discovery through real HA actions and SDK callbacks."""

import asyncio
from collections.abc import AsyncGenerator, Callable
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import custom_components
from custom_components.ezviz_cloud import diagnostics, services
from custom_components.ezviz_cloud.const import DOMAIN
from custom_components.ezviz_cloud.push_discovery import PushDiscovery
from custom_components.ezviz_cloud.runtime import EzvizConfigEntry, RuntimeCleanup
import probatio
import pytest

from homeassistant import loader
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.service import async_get_all_descriptions

from . import test_device_status_events
from .test_device_status_events import Listener, _report

from tests.runtime.test_hardening import entry_for

listener = test_device_status_events.listener


@pytest.fixture
async def account(
    hass: HomeAssistant, listener: Listener, monkeypatch: pytest.MonkeyPatch
) -> AsyncGenerator[EzvizConfigEntry]:
    """Enable native action registration without connecting any accounts."""
    entry = hass.config_entries.async_get_entry(listener.handler._entry)
    assert entry is not None
    entry.runtime_data = RuntimeCleanup(hass, listener.coordinator, listener.handler)
    entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    auth = SimpleNamespace(
        async_get_user=AsyncMock(
            side_effect=lambda uid: SimpleNamespace(is_admin=uid == "admin")
        )
    )
    monkeypatch.setattr(hass, "auth", auth, raising=False)
    loader.async_setup(hass)
    component = loader.Integration.resolve_from_root(hass, custom_components, DOMAIN)
    assert component is not None
    hass.data[loader.DATA_INTEGRATIONS][DOMAIN] = component
    services.async_setup_services(hass)
    try:
        yield entry
    finally:
        listener.handler.discovery.clear()


async def _call(
    hass: HomeAssistant,
    entry: EzvizConfigEntry,
    operation: str | None = None,
    *,
    user: str | None = "admin",
    **options: object,
) -> dict[str, Any] | None:
    data = {"config_entry_id": entry.entry_id, **options}
    if operation:
        data["operation"] = operation
    return await hass.services.async_call(
        DOMAIN,
        "push_discovery" if operation else "get_unknown_pushes",
        data,
        blocking=True,
        context=Context(user_id=user),
        return_response=not operation,
    )


async def test_summary_only_and_status_routing(
    hass: HomeAssistant, account: EzvizConfigEntry, listener: Listener
) -> None:
    """Count both LED representations and exact outcomes without sampling them."""
    report = diagnostics.async_get_config_entry_diagnostics
    descriptions = (await async_get_all_descriptions(hass))[DOMAIN]
    assert (
        descriptions["push_discovery"]["fields"]["config_entry_id"]["selector"][
            "config_entry"
        ]["integration"]
        == DOMAIN
    )
    assert "get_unknown_pushes" in descriptions
    await listener.deliver(_report(key="BEFORE"))
    assert "push_discovery" not in await report(hass, account)
    assert not (await _call(hass, account))["samples"]
    await _call(hass, account, "start")
    await listener.deliver(_report())
    await listener.deliver(
        _report(
            version="v4",
            domain="IndicatorLight",
            key="IndicatorLightCfg",
            value={"mode": "lightKeepOn", "enabled": True},
        )
    )
    await listener.deliver(
        _report(
            version="v4",
            domain="Microphone",
            key="MicrophoneVolume",
            localIndex="2",
            value={"volume": 75, "url": "PRIVATE"},
        )
    )
    assert len(listener.events) == 1
    assert not listener.raw
    capture = (await report(hass, account))["push_discovery"]
    assert capture["active"] and capture["counts"] == {"observed": 3}
    assert not capture["private_capture"]
    assert "PRIVATE" not in json.dumps(capture)
    led, feature, mic = capture["rows"]
    assert led["property"] == "switch_3" and led["device"] == "device_1"
    assert led["setting"] == feature["setting"] == "status_led"
    assert led["outcomes"] == {"emitted": 1}
    assert feature["outcomes"] == {"duplicate": 1}
    assert mic["outcomes"] == {"unmapped": 1}
    assert mic["channel"] == 2 and mic["fields"] == "volume:number"
    assert mic["property"] == "Microphone/MicrophoneVolume"
    assert not (await _call(hass, account))["samples"]


async def test_private_samples_separate_and_unmodified(
    hass: HomeAssistant,
    account: EzvizConfigEntry,
    listener: Listener,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Only a separate action returns raw unknowns, not logs, HA events or diagnostics."""
    await _call(hass, account, "start_with_samples", duration_minutes=5)
    await listener.deliver(_report())
    messages = []
    for i in range(3):
        msg = _report(
            version="v4",
            domain="PRIVATE/DOMAIN",
            key="PRIVATE_KEY",
            value={
                "enabled": False,
                "PRIVATE_FIELD": [i, "SECRET"],
                "url": "https://example.invalid/PRIVATE",
            },
        )
        messages.append(msg)
        await listener.deliver(msg)
    second = _report(
        version="v4",
        domain="PRIVATE/DOMAIN",
        key="OTHER_KEY",
        value={"enabled": False, "PRIVATE_FIELD": 123},
    )
    await listener.deliver(second)
    assert not listener.raw and len(listener.events) == 1
    await _call(hass, account, "stop")
    await listener.deliver(_report(key="AFTER"))
    report = await diagnostics.async_get_config_entry_diagnostics(hass, account)
    capture = report["push_discovery"]
    assert not capture["active"] and capture["sample_count"] == 3
    assert capture["counts"] == {"observed": 5}
    _, one, two = capture["rows"]
    assert one["outcomes"] == {"unmapped": 3} and one["fields"] == "enabled:boolean"
    assert (
        one["property"].startswith("property_") and one["property"] != two["property"]
    )
    device = dr.async_get(hass).async_get(listener.device_id)
    assert device is not None
    device_report = await diagnostics.async_get_device_diagnostics(
        hass, account, device
    )
    assert "push_discovery" not in device_report
    for sentinel in ("CAM001", "SECRET", "PRIVATE", "OTHER_KEY", "AFTER"):
        assert sentinel not in json.dumps([report, device_report, listener.events])
        assert sentinel not in caplog.text
    samples = (await _call(hass, account))["samples"]
    assert [x["message"] for x in samples] == [messages[0], messages[2], second]
    assert samples[0]["row"] == samples[1]["row"] == one["row"]
    samples[0]["message"].clear()
    assert (await _call(hass, account))["samples"][0]["message"] == messages[0]
    await _call(hass, account, "clear")
    assert "push_discovery" not in await diagnostics.async_get_config_entry_diagnostics(
        hass, account
    )
    assert not (await _call(hass, account))["samples"]


async def test_unknown_families_and_attribution(
    hass: HomeAssistant, account: EzvizConfigEntry, listener: Listener
) -> None:
    """Retain opaque CSV slots and new codes even when ext lacks a usable serial."""
    await _call(hass, account, "start_with_samples")
    await listener.deliver({"ext": "77,PRIVATE,ABC,007"})
    await listener.deliver(
        {
            "ext": {
                "device_serial": "CAM001",
                "channel_type": "1",
                "channel_no": "0",
                "alert_type_code": 10002,
            }
        }
    )
    event = {
        "ext": {
            "device_serial": "CAM001",
            "channel_type": "1",
            "channel_no": "2",
            "alert_type_code": 45555,
            "subType": "581",
            "msgId": "PRIVATE",
        }
    }
    await listener.deliver(event)
    await listener.deliver(_report(device_serial="OTHER"))
    await listener.deliver({"alert": "PRIVATE"})
    await listener.deliver(_report(deviceSerial="FOREIGN", key="switch_9"))
    assert len(listener.raw) == 2 and listener.raw[1]["device_id"] == listener.device_id
    capture = (await diagnostics.async_get_config_entry_diagnostics(hass, account))[
        "push_discovery"
    ]
    tail, known, alarm, conflict, missing, foreign = capture["rows"]
    assert tail["family"] == 77 and tail["identity"] == "no_ext_serial"
    assert tail["opaque_fields"] == 3 and tail["device"] == "unattributed"
    assert known["channel"] == 0 and known["alert_type_code"] == 10002
    assert (
        alarm["channel"] == 2
        and alarm["alert_type_code"] == 45555
        and alarm["subType"] == 581
    )
    assert alarm["outcomes"] == {"forwarded": 1}
    assert conflict["identity"] == "conflicting_identifiers"
    assert missing["family"] == "missing_ext" and "channel" not in missing
    assert foreign["identity"] == "not_in_inventory" and "property" not in foreign
    assert "PRIVATE" not in json.dumps(capture)
    samples = (await _call(hass, account))["samples"]
    assert len(samples) == 5
    assert samples[0]["message"]["ext"]["raw_fields"] == ["PRIVATE", "ABC", "007"]
    assert samples[1]["message"] == event
    assert "device_id" not in samples[1]["message"]


@pytest.mark.parametrize("user", [None, "not_admin"])
@pytest.mark.parametrize("operation", [None, "start_with_samples", "stop", "clear"])
async def test_admin_required(
    hass: HomeAssistant,
    account: EzvizConfigEntry,
    user: str | None,
    operation: str | None,
) -> None:
    """No anonymous/system or ordinary user access, even to stop or erase."""
    with pytest.raises(Unauthorized):
        await _call(hass, account, operation, user=user)


async def test_lifecycle_and_account_isolation(
    hass: HomeAssistant, account: EzvizConfigEntry, listener: Listener
) -> None:
    """A stopped window is frozen. Unload and replacement invalidate queued work."""
    other = entry_for(hass)
    with pytest.raises(ServiceValidationError):
        await _call(hass, other, "start")
    for duration in (0, 10081):
        with pytest.raises(probatio.Invalid):
            await _call(hass, account, "start", duration_minutes=duration)
    await _call(hass, account, "start_with_samples", duration_minutes=10080)
    await listener.deliver(_report(key="opaque"))
    other_push = type(listener.handler)(hass, listener.handler._client, other.entry_id)
    other.runtime_data = RuntimeCleanup(hass, listener.coordinator, other_push)
    other._async_set_state(hass, ConfigEntryState.LOADED, None)
    assert not (await _call(hass, other))["samples"]
    with pytest.raises(ServiceValidationError):
        await _call(hass, account, "start")
    assert len((await _call(hass, account))["samples"]) == 1
    discovery = listener.handler.discovery
    previous = discovery.observe(_report(key="OLD"))
    assert previous is not None
    await _call(hass, account, "stop")
    await _call(hass, account, "start_with_samples")
    discovery.record(previous, "unmapped", in_inventory=True)
    assert not (await _call(hass, account))["samples"]
    await listener.deliver(_report(key="opaque"))
    await listener.handler.async_stop()
    assert discovery.snapshot({}) is None
    assert not discovery.private_samples()["samples"]


async def test_discovery_timers_and_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cap metadata, first/latest private samples and record discarded data."""
    discovery = PushDiscovery()
    loop = asyncio.get_running_loop()
    timers = []
    later = loop.call_later

    def track(
        seconds: float, func: Callable[..., None], *args: object
    ) -> asyncio.TimerHandle:
        handle = later(seconds, func, *args)
        timers.append((seconds, func, handle))
        return handle

    monkeypatch.setattr(loop, "call_later", track)
    started = discovery.start(1, private=True)
    assert started

    def record(key: str, value: object) -> None:
        obs = discovery.observe(_report(key=key, value=value))
        assert obs is not None
        discovery.record(obs, "unmapped", in_inventory=True)

    for i in range(257):
        record(f"unknown_{i}", True)
    record("huge", "x" * 17000)
    snap = discovery.snapshot({})
    assert snap is not None and len(snap["rows"]) == 256
    assert snap["counts"] == {"observed": 258, "overflow": 2}
    assert snap["sample_count"] == 256
    assert len(discovery.private_samples()["samples"]) == 256
    # Two 16 KiB examples per signature must leave exactly 32 complete groups.
    discovery.clear()
    started = discovery.start(1, private=True)
    assert started
    for i in range(256):
        key = f"unknown_{i}"
        overhead = len(json.dumps(_report(key=key, value=""), separators=(",", ":")))
        for char in ("a", "b", "c"):
            record(key, char * (16384 - overhead))
    snap = discovery.snapshot({})
    assert snap is not None and snap["counts"] == {
        "observed": 768,
        "sample_evictions": 224,
    }
    assert snap["sample_count"] == 64
    samples = discovery.private_samples()["samples"]
    assert len({s["row"] for s in samples}) == 32
    assert [s["message"]["ext"]["value"][0] for s in samples] == ["a", "c"] * 32
    assert (
        sum(
            len(json.dumps(sample["message"], separators=(",", ":")))
            for sample in samples
        )
        == 1048576
    )
    initial_timer = timers.pop(0)[2]
    assert initial_timer.cancelled()
    assert timers[0][0] == 60
    timers[0][1]()
    assert timers[0][2].cancelled() and timers[1][0] == 86400
    assert discovery.observe(_report()) is None
    timers[1][1]()
    assert timers[1][2].cancelled() and discovery.snapshot({}) is None
    assert not discovery.private_samples()["samples"]
    started = discovery.start(1, private=True)
    assert started
    record("huge", "x" * 17000)
    snap = discovery.snapshot({})
    assert snap is not None and snap["counts"]["sample_skipped"] == 1
    assert snap["sample_count"] == 0
    discovery.clear()


async def test_numeric_switch_lens_and_subtype(
    hass: HomeAssistant, account: EzvizConfigEntry, listener: Listener
) -> None:
    """A numeric fallback and an unknown subtype still need an example."""
    await _call(hass, account, "start_with_samples")
    listener.coordinator.data["CAM001"]["SWITCH"] = [
        {"type": 31, "enable": 1, "channelNo": 0}
    ]
    messages = [
        _report(key="switch_31"),
        _report(localIndex="4"),
        {
            "ext": {
                "device_serial": "CAM001",
                "channel_type": "1",
                "channel_no": "1",
                "alert_type_code": 10002,
                "subType": "555",
            }
        },
        _report(version=2),
        _report(key="switch_3", value="true"),
    ]
    for message in messages:
        await listener.deliver(message)
    assert [v["setting"] for v in listener.events] == ["switch_31"]
    assert [
        item["message"] for item in (await _call(hass, account))["samples"]
    ] == messages
    public = await diagnostics.async_get_config_entry_diagnostics(hass, account)
    rows = public["push_discovery"]["rows"]
    assert [row["outcomes"] for row in rows] == [
        {"emitted": 1},
        {"scope_mismatch": 1},
        {"forwarded": 1},
        {"invalid": 1},
        {"unmapped": 1},
    ]
    assert rows[1]["channel"] == 4
    assert rows[2]["subType"] == 555
    assert public["push"]["delivery"]["direct"] == 0
    assert public["push"]["delivery"]["decoded"] == len(messages)
    await _call(hass, account, "clear")
    assert (
        "direct"
        not in (await diagnostics.async_get_config_entry_diagnostics(hass, account))[
            "push"
        ]["delivery"]
    )


async def test_opaque_names_reset(
    hass: HomeAssistant, account: EzvizConfigEntry, listener: Listener
) -> None:
    """Never promote arbitrary JSON family names to diagnostic fields."""
    labels = []
    for _ in range(2):
        await _call(hass, account, "start_with_samples")
        for kind in ("PRIVATE-1", "PRIVATE-2", "PRIVATE-1"):
            await listener.deliver(
                {
                    "ext": {
                        "x-type": kind,
                        "deviceSerial": "CAM001",
                        "details": "PRIVATE",
                    }
                }
            )
        await listener.deliver(_report(key="PRIVATE_3"))
        await _call(hass, account, "stop")
        public = await diagnostics.async_get_config_entry_diagnostics(hass, account)
        assert "PRIVATE" not in json.dumps(public)
        first, second, prop = public["push_discovery"]["rows"]
        assert first["family"] != second["family"]
        assert first["family"].startswith("json_")
        assert first["outcomes"] == {"unattributed": 2}
        assert len((await _call(hass, account))["samples"]) == 4
        labels.append((first["family"], prop["property"]))
    assert all(x != y for x, y in zip(*labels, strict=True))


@pytest.mark.parametrize(
    ("family", "field"),
    [
        (2, "leave_event_code"),
        (3, "device_event_code"),
        (4, "system_event_code"),
        (14, "calling_type"),
    ],
)
async def test_family_specific_codes(
    hass: HomeAssistant,
    account: EzvizConfigEntry,
    listener: Listener,
    family: int,
    field: str,
) -> None:
    """No meaning is inferred from another family's CSV slot."""
    await _call(hass, account, "start_with_samples")
    message = {
        "ext": {
            "channel_type": family,
            field: "91",
            "device_serial": "CAM001",
            "channel_no": -1,
            "alert_type_code": "12345",
            "calling_id": "PRIVATE",
        }
    }
    await listener.deliver(message)
    capture = (await diagnostics.async_get_config_entry_diagnostics(hass, account))[
        "push_discovery"
    ]
    (row,) = capture["rows"]
    assert row["family"] == family and row[field] == 91
    assert {"channel", "alert_type_code", "calling_id"}.isdisjoint(row)
    assert "PRIVATE" not in json.dumps(capture)
    assert (await _call(hass, account))["samples"][0]["message"] == message
