"""Shared native camera setup and synthetic JPEG helpers."""

from datetime import timedelta
from io import BytesIO
import logging
from types import SimpleNamespace

import custom_components
from custom_components.ezviz_cloud import camera, config_flow
from custom_components.ezviz_cloud.const import DOMAIN
from custom_components.ezviz_cloud.coordinator import EzvizDataUpdateCoordinator
from PIL import Image
import pytest
import requests

from homeassistant import loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import EntityPlatform

from tests.runtime.core_policy.test_ptz_position import camera_target


def setup_camera_integration(hass: HomeAssistant) -> None:
    """Load actual metadata without setting up an account or any network transport."""
    loader.async_setup(hass)
    component = loader.Integration.resolve_from_root(hass, custom_components, DOMAIN)
    assert component is not None
    hass.data[loader.DATA_INTEGRATIONS][DOMAIN] = component
    hass.data[loader.DATA_COMPONENTS][f"{DOMAIN}.config_flow"] = config_flow


def dual(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> tuple[
    EzvizDataUpdateCoordinator, camera.EzvizCamera, list[requests.PreparedRequest]
]:
    """Use synthetic metadata and real published/candidate SDK serializers."""
    coordinator, legacy, sent, _ = camera_target(hass, monkeypatch)
    coordinator.data["CAM001"]["supportExt"] = {"724": "1"}
    coordinator.data["CAM001"]["resourceInfos"] = [
        {"resourceIdentifier": "Video", "localIndex": 1},
        {"resourceIdentifier": "Video_1", "localIndex": "2"},
    ]
    coordinator.inventory_data = {"CAM001": dict(coordinator.data["CAM001"])}
    coordinator.config_entry.runtime_data = SimpleNamespace(coordinator=coordinator)
    return coordinator, legacy, sent


async def add(hass: HomeAssistant, entity: Entity, domain: str) -> EntityPlatform:
    """Exercise the native platform, registry identities and translations."""
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain=domain,
        platform_name=DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platform.config_entry = entity.coordinator.config_entry
    await platform.platform_data.async_load_translations()
    await platform.async_add_entities([entity])
    return platform


def jpeg(color: str) -> bytes:
    """Create distinguishable valid synthetic frames."""
    with BytesIO() as output, Image.new("RGB", (8, 8), color) as frame:
        frame.save(output, format="JPEG")
        return output.getvalue()
