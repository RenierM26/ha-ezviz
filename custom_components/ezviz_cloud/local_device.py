"""Cloud-free EZVIZ devices served by the integration's own LBS/DAS.

EZVIZ ``ezDevSDK`` devices such as the CS-T30 smart plug normally keep an
encrypted MQTT session with the vendor cloud. When the device's LBS host name
is redirected to Home Assistant (router DNS override or NAT), this module
answers it instead: the device authenticates with keys derived from its serial
and printed verification code, then pushes state and accepts commands locally.

Local-device config entries are independent of cloud-account entries: no
account, token, coordinator or cloud platform is involved, and cloud entries
never reach this module.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import (
    ATTR_SERIAL,
    CONF_LOCAL_SERVER_ADDRESS,
    CONF_VERIFICATION_CODE,
    DOMAIN,
    MANUFACTURER,
)

try:
    from pyezvizapi.selfhosted import (
        DEFAULT_DAS_PORT,
        DEFAULT_LBS_PORT,
        SWITCH_RELAY,
        SWITCH_STATUS_LED,
        DeviceCommandError,
        DeviceNotConnected,
        DeviceState,
        SelfHostedServer,
    )
except ImportError:  # SDK release that predates the self-hosted server
    from ._selfhosted_compat import (
        DEFAULT_DAS_PORT,
        DEFAULT_LBS_PORT,
        SWITCH_RELAY,
        SWITCH_STATUS_LED,
        DeviceCommandError,
        DeviceNotConnected,
        DeviceState,
        SelfHostedServer,
    )

_LOGGER = logging.getLogger(__name__)

LOCAL_PLATFORMS: list[Platform] = [Platform.SWITCH]
# Devices reach the LBS on its fixed vendor port; listen on every interface.
LOCAL_SERVER_HOST: str | None = None
LOCAL_LBS_PORT = DEFAULT_LBS_PORT
LOCAL_DAS_PORT = DEFAULT_DAS_PORT
_HUB_KEY = "_local_device_server"
_HUB_LOCK_KEY = "_local_device_server_lock"


@dataclass
class LocalServerHub:
    """One LBS/DAS listener pair shared by every local-device entry."""

    server: SelfHostedServer
    listeners: dict[str, set[Callable[[], None]]]
    entries: set[str] = field(default_factory=set)
    remove_stop_listener: Callable[[], None] | None = None

    @callback
    def async_listen(
        self, serial: str, update: Callable[[], None]
    ) -> Callable[[], None]:
        """Call ``update`` whenever the device's state changes."""
        self.listeners.setdefault(serial, set()).add(update)

        @callback
        def remove() -> None:
            self.listeners.get(serial, set()).discard(update)

        return remove


@dataclass
class LocalDeviceRuntime:
    """Runtime data of one local-device entry."""

    hub: LocalServerHub
    serial: str

    @property
    def state(self) -> DeviceState:
        """Live state of the device."""
        return self.hub.server.state(self.serial)


type LocalDeviceConfigEntry = ConfigEntry[LocalDeviceRuntime]


async def _async_get_hub(hass: HomeAssistant, address: str) -> LocalServerHub:
    domain_data = hass.data.setdefault(DOMAIN, {})  # pylint: disable=home-assistant-use-runtime-data
    lock: asyncio.Lock = domain_data.setdefault(_HUB_LOCK_KEY, asyncio.Lock())
    async with lock:
        hub: LocalServerHub | None = domain_data.get(_HUB_KEY)
        if hub is not None:
            if hub.server.das_address != address:
                _LOGGER.warning(
                    "Local EZVIZ server already announces %s; ignoring %s",
                    hub.server.das_address,
                    address,
                )
            return hub
        listeners: dict[str, set[Callable[[], None]]] = {}

        def dispatch(serial: str) -> None:
            for update in list(listeners.get(serial, ())):
                update()

        server = SelfHostedServer(
            {},
            das_address=address,
            host=LOCAL_SERVER_HOST,
            lbs_port=LOCAL_LBS_PORT,
            das_port=LOCAL_DAS_PORT,
            on_update=dispatch,
        )
        try:
            await server.start()
        except OSError as err:
            raise ConfigEntryNotReady(
                f"Cannot open local EZVIZ server ports {server.lbs_port}/{server.das_port}: {err}"
            ) from err
        hub = LocalServerHub(server, listeners)
        domain_data[_HUB_KEY] = hub

        async def stop(_event: Event) -> None:
            hub.remove_stop_listener = None  # fired listen_once listeners are gone
            await server.stop()

        hub.remove_stop_listener = hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, stop
        )
        return hub


async def async_setup_local_entry(
    hass: HomeAssistant, entry: LocalDeviceConfigEntry
) -> bool:
    """Start serving one device and set up its entities."""
    serial: str = entry.data[ATTR_SERIAL]
    hub = await _async_get_hub(hass, entry.data[CONF_LOCAL_SERVER_ADDRESS])
    hub.server.add_device(serial, entry.data[CONF_VERIFICATION_CODE])
    hub.entries.add(entry.entry_id)
    entry.runtime_data = LocalDeviceRuntime(hub, serial)

    @callback
    def update_device_registry() -> None:
        info = hub.server.state(serial).info
        if not info:
            return
        registry = dr.async_get(hass)
        device = registry.async_get_device_by_identifier(
            _identifier(serial), entry.entry_id
        )
        if device is None:
            return
        model = info.get("DevType")
        firmware = info.get("FirmwareVersion")
        if device.model != model or device.sw_version != firmware:
            registry.async_update_device(device.id, model=model, sw_version=firmware)

    remove_listener = hub.async_listen(serial, update_device_registry)
    entry.async_on_unload(remove_listener)
    try:
        await hass.config_entries.async_forward_entry_setups(entry, LOCAL_PLATFORMS)
    except BaseException:
        # A failed setup is not unloaded: undo the registration here so the
        # device and the listening ports are not left behind.
        remove_listener()
        await _async_release(hass, hub, entry.entry_id, serial)
        raise
    return True


async def _async_release(
    hass: HomeAssistant, hub: LocalServerHub, entry_id: str, serial: str
) -> None:
    """Stop serving one entry's device; close the hub with the last entry."""
    hub.server.remove_device(serial)
    hub.entries.discard(entry_id)
    if hub.entries:
        return
    domain_data = hass.data.get(DOMAIN, {})  # pylint: disable=home-assistant-use-runtime-data
    if domain_data.get(_HUB_KEY) is hub:
        domain_data.pop(_HUB_KEY)
    if hub.remove_stop_listener is not None:
        hub.remove_stop_listener()
        hub.remove_stop_listener = None
    await hub.server.stop()


async def async_unload_local_entry(
    hass: HomeAssistant, entry: LocalDeviceConfigEntry
) -> bool:
    """Stop serving the device; close the listeners with the last entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, LOCAL_PLATFORMS)
    if not unload_ok:
        return False
    runtime = entry.runtime_data
    await _async_release(hass, runtime.hub, entry.entry_id, runtime.serial)
    return True


def _identifier(serial: str) -> tuple[str, str]:
    # Separate from cloud-inventory identifiers so a device that is also on a
    # cloud account never mixes entities or removal checks across entry types.
    return (DOMAIN, f"local:{serial}")


@dataclass(frozen=True, kw_only=True)
class _LocalSwitchDescription:
    key: str
    switch_type: int
    translation_key: str | None
    entity_category: EntityCategory | None


LOCAL_SWITCHES = (
    _LocalSwitchDescription(
        key="relay",
        switch_type=SWITCH_RELAY,
        translation_key=None,
        entity_category=None,
    ),
    _LocalSwitchDescription(
        key="status_led",
        switch_type=SWITCH_STATUS_LED,
        translation_key="local_status_led",
        entity_category=EntityCategory.CONFIG,
    ),
)


async def async_setup_local_switches(
    hass: HomeAssistant,
    entry: LocalDeviceConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add relay and status-LED switches for a local device."""
    async_add_entities(
        EzvizLocalSwitch(entry, description) for description in LOCAL_SWITCHES
    )


class EzvizLocalSwitch(SwitchEntity):
    """A device switch controlled over the local DAS session."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(
        self, entry: LocalDeviceConfigEntry, description: _LocalSwitchDescription
    ) -> None:
        """Bind the switch to its entry runtime."""
        self._runtime = entry.runtime_data
        self._switch_type = description.switch_type
        serial = self._runtime.serial
        self._attr_unique_id = f"local_{serial}_{description.key}"
        self._attr_entity_category = description.entity_category
        if description.translation_key is None:
            self._attr_name = None  # main feature: entity takes the device name
        else:
            self._attr_translation_key = description.translation_key
        info: dict[str, Any] = self._runtime.state.info
        self._attr_device_info = DeviceInfo(
            identifiers={_identifier(serial)},
            manufacturer=MANUFACTURER,
            name=entry.title,
            model=info.get("DevType"),
            sw_version=info.get("FirmwareVersion"),
            serial_number=serial,
        )

    async def async_added_to_hass(self) -> None:
        """Follow pushed device state."""
        self.async_on_remove(
            self._runtime.hub.async_listen(
                self._runtime.serial, self.async_write_ha_state
            )
        )

    @property
    def available(self) -> bool:
        """Connected, and the device has reported this switch."""
        state = self._runtime.state
        return state.connected and self._switch_type in state.switches

    @property
    def is_on(self) -> bool | None:
        """Last state pushed by the device."""
        return self._runtime.state.switches.get(self._switch_type)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Switch on and wait for the device's confirmation."""
        await self._async_set(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Switch off and wait for the device's confirmation."""
        await self._async_set(False)

    async def _async_set(self, enabled: bool) -> None:
        try:
            await self._runtime.hub.server.set_switch(
                self._runtime.serial, self._switch_type, enabled
            )
        except DeviceNotConnected as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="local_device_offline"
            ) from err
        except (DeviceCommandError, TimeoutError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="local_command_failed"
            ) from err
