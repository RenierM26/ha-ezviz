"""Exercise Home Assistant's device deletion against a synthetic EZVIZ account."""

import asyncio
from itertools import count
import json
from unittest.mock import Mock

from pyezvizapi import EzvizClient
import pytest

import custom_components
from custom_components.ezviz_cloud.const import ATTR_TYPE_CLOUD, DOMAIN
from custom_components.ezviz_cloud.coordinator import EzvizDataUpdateCoordinator
from custom_components.ezviz_cloud.runtime import RuntimeCleanup
from homeassistant import loader
from homeassistant.components import websocket_api
from homeassistant.components.config import device_registry
from homeassistant.components.websocket_api.connection import current_connection
from homeassistant.config_entries import (
    ConfigEntryState,
    current_entry,
    support_remove_from_device,
)
from homeassistant.const import CONF_TYPE
from homeassistant.helpers import device_registry as dr, entity_registry as er
from tests.acceptance.helpers import AcceptanceEntry


@pytest.fixture
def dispatch_removal(hass):
    """Dispatch the registered command through HA's authenticated connection."""
    hass.data[websocket_api.DOMAIN] = {}
    device_registry.async_setup(hass)
    replies = asyncio.Queue()
    ids = count(1)
    token = current_connection.set(None)
    user = Mock(is_admin=True, id="synthetic-user")
    user.name = "Synthetic user"
    connection = websocket_api.ActiveConnection(Mock(), hass, replies.put_nowait, user, None, None)

    async def dispatch(device_id, *, admin=True):
        user.is_admin = admin
        msg_id = next(ids)
        connection.async_handle(
            {"id": msg_id, "type": "config/device_registry/remove", "device_id": device_id}
        )
        async with asyncio.timeout(5):
            reply = await replies.get()
        if isinstance(reply, (str, bytes)):
            reply = json.loads(reply)
        assert reply["id"] == msg_id
        assert reply["type"] == "result"
        return reply

    yield dispatch
    connection.async_handle_close()
    current_connection.reset(token)


async def assert_removal(dispatch, device, *, expected):
    """Run the removal and check its result independently."""
    result = await dispatch(device.id)
    assert result["success"] is expected


async def assert_dispatch_guards(dispatch_removal, device_id_to_remove):
    """Require schema and admin enforcement before touching the registry."""
    for device_id, admin, code in (
        (device_id_to_remove, False, "unauthorized"),
        (123, True, "invalid_format"),
    ):
        rejected = await dispatch_removal(device_id, admin=admin)
        assert rejected["success"] is False
        assert rejected["error"]["code"] == code


@pytest.mark.parametrize(
    "invalid_inventory",
    [
        pytest.param([OSError("EZVIZ unavailable")], id="unavailable"),
        pytest.param(
            [{"meta": {"code": 200}, "page": {"hasNext": False}}],
            id="missing-inventory-section",
        ),
        pytest.param(
            [
                {
                    "meta": {"code": 200},
                    "page": {"hasNext": True},
                    "deviceInfos": {"deviceSerial": "STALE"},
                },
                {
                    "meta": {"code": 200},
                    "page": {"hasNext": False},
                    "deviceInfos": [],
                },
            ],
            id="non-list-page-before-empty-final-page",
        ),
        pytest.param(
            [
                {
                    "meta": {"code": 200},
                    "page": {},
                    "deviceInfos": [{"deviceSerial": "OTHER"}],
                },
                {
                    "meta": {"code": 200},
                    "page": {"hasNext": False},
                    "deviceInfos": [{"deviceSerial": "STALE"}],
                },
            ],
            id="missing-has-next-before-camera-page",
        ),
    ],
)
async def test_delete_device_through_ha(hass, monkeypatch, invalid_inventory, dispatch_removal):
    """Protect present cameras and the account alarm, and remove stale entities."""
    api = EzvizClient(
        token={
            "session_id": "synthetic",
            "api_url": "api.example.invalid",
            "username": "synthetic-user",
        }
    )
    entry = AcceptanceEntry(domain=DOMAIN, data={CONF_TYPE: ATTR_TYPE_CLOUD}, unique_id="account")
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    loader.async_setup(hass)
    integration = loader.Integration.resolve_from_root(hass, custom_components, DOMAIN)
    assert integration is not None
    hass.data[loader.DATA_INTEGRATIONS][DOMAIN] = integration
    entry.supports_remove_device = await support_remove_from_device(hass, DOMAIN)
    assert entry.supports_remove_device
    context = current_entry.set(entry)
    try:
        coordinator = EzvizDataUpdateCoordinator(hass, config_entry=entry, api=api, api_timeout=2)
    finally:
        current_entry.reset(context)
    entry.runtime_data = RuntimeCleanup(hass, coordinator)

    # The rendered poll is cached and still shows the previously known camera.
    # A different account device that never rendered may still be on the list.
    coordinator.data = {"STALE": {}}
    request = Mock()
    monkeypatch.setattr(api, "_request_json", request)
    registry = dr.async_get(hass)
    entities = er.async_get(hass)
    stale = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "STALE")}
    )
    present = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "PRESENT")}
    )
    alarm = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "account")}
    )
    stale_entity = entities.async_get_or_create(
        "camera", DOMAIN, "STALE", config_entry=entry, device_id=stale.id
    )

    try:
        await assert_dispatch_guards(dispatch_removal, stale.id)
        await assert_removal(dispatch_removal, alarm, expected=False)
        request.assert_not_called()

        request.side_effect = invalid_inventory
        await assert_removal(dispatch_removal, stale, expected=False)
        await hass.async_block_till_done()
        assert registry.async_get(stale.id) is not None
        assert entities.async_get(stale_entity.entity_id) is not None

        # Preserve an offline camera on the second page, even while absent from
        # the coordinator's rendered data.
        first_page = {
            "meta": {"code": 200},
            "page": {"hasNext": True},
            "deviceInfos": [{"deviceSerial": "OTHER"}],
        }
        last_page = {
            "meta": {"code": 200},
            "page": {"hasNext": False},
            "deviceInfos": [{"deviceSerial": "PRESENT", "status": 0}],
        }
        request.side_effect = [first_page, last_page, first_page, last_page]
        await assert_removal(dispatch_removal, present, expected=False)
        assert registry.async_get(present.id) is not None

        await assert_removal(dispatch_removal, stale, expected=True)
        await hass.async_block_till_done()
        assert registry.async_get(stale.id) is None
        assert entities.async_get(stale_entity.entity_id) is None
        assert registry.async_get(present.id) is not None
        assert registry.async_get(alarm.id) is not None
    finally:
        await coordinator.async_close()
